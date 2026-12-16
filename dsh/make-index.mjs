import { mkdir, readFile, writeFile } from 'node:fs/promises';
import { dirname, resolve } from 'node:path';

async function main() {
  const [repositoryArgument, publishedAt, output = 'dist/index.json', extra] = process.argv.slice(2);
  if (!repositoryArgument || !publishedAt || extra) {
    throw new Error('Usage: node dsh/make-index.mjs <GitHub repository URL> <npm publication timestamp in ISO 8601> [output file]');
  }

  const repository = new URL(repositoryArgument);
  const repositoryPath = repository.pathname.replace(/\/$/, '').replace(/\.git$/, '');
  if (repository.origin !== 'https://github.com' || repository.username || repository.password ||
      repository.search || repository.hash || !/^\/[a-z0-9_.-]+\/[a-z0-9_.-]+$/i.test(repositoryPath)) {
    throw new Error('Use the HTTPS URL of the GitHub repository root.');
  }
  const timestamp = Date.parse(publishedAt);
  if (!/^\d{4}-\d{2}-\d{2}T.*Z$/.test(publishedAt) || !Number.isFinite(timestamp) || timestamp <= 0) {
    throw new Error('Use the npm publication timestamp in UTC, for example 2026-12-08T09:00:00.000Z.');
  }

  const [manifest, english, chinese] = await Promise.all([
    new URL('../package.json', import.meta.url),
    new URL('../locale/en.json', import.meta.url),
    new URL('../locale/zh.json', import.meta.url),
  ].map(async (file) => JSON.parse(await readFile(file, 'utf8'))));
  const title = { en: english.meta.title, zh: chinese.meta.title };
  const sourceUrl = `${repository.origin}${repositoryPath}`;
  const index = {
    format: 1,
    title,
    plugins: [{
      name: manifest.name,
      title,
      icon: `https://raw.githubusercontent.com${repositoryPath}/v${manifest.version}/${manifest.icon}`,
      description: { en: english.meta.description, zh: chinese.meta.description },
      homepage: `${sourceUrl}#readme`,
      repository: { url: sourceUrl },
      versions: [{
        version: manifest.version,
        publishTimestamp: Math.floor(timestamp / 1000),
        source: { type: 'npm', registry: 'https://registry.npmjs.org/' },
        engines: { dsh: manifest.engines.dsh },
      }],
    }],
  };

  const outputPath = resolve(output);
  await mkdir(dirname(outputPath), { recursive: true });
  await writeFile(outputPath, `${JSON.stringify(index, null, 2)}\n`, 'utf8');
  console.log(outputPath);
}

main().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
