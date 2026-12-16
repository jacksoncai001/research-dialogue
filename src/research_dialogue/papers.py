"""Search scholarly indexes, acquire public PDFs, and ingest local papers."""

from __future__ import annotations

import hashlib
import html
import http.client
import io
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date
from importlib.metadata import version
from itertools import zip_longest
from pathlib import Path
from urllib.parse import quote, urlencode, urljoin, urlsplit

_PDF_LIMIT = 32 * 1024 * 1024
_JSON_LIMIT = 2 * 1024 * 1024
_FETCH_TIMEOUT = 18
_QUICK_INDEX_TIMEOUT = 6
# Keep the worker count bounded even if a system DNS lookup outlives its deadline.
_INDEX_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="paper-index")
_USER_AGENT = "research-dialogue/0.1 (scholarly evidence research)"
_DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"?#]+", re.IGNORECASE)
_ARXIV_ID = r"(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?"
_ACADEMIC_ORIGINS = {
    "api.crossref.org", "api.datacite.org", "arxiv.org", "export.arxiv.org", "www.arxiv.org",
    "ktisis.cut.ac.cy",
}
_PROXY_ADDRESS_RANGE = ipaddress.ip_network("198.18.0.0/15")
_MARKITDOWN_TIMEOUT = 45
_MARKITDOWN_SCRIPT = """
import sys
from markitdown import MarkItDown

converted = MarkItDown(enable_plugins=False).convert_local(sys.argv[1])
sys.stdout.write(converted.text_content or "")
"""


class _FetchError(ValueError):
    """A network failure described without echoing a URL or its credentials."""


class _PublicHTTPSConnection(http.client.HTTPSConnection):
    """Pin the validated address while still verifying TLS against the hostname."""

    def __init__(self, host: str, addresses: list[str], timeout: float) -> None:
        super().__init__(host, port=443, timeout=timeout)
        self.addresses = addresses

    def connect(self) -> None:
        deadline = time.monotonic() + self.timeout
        for address in self.addresses:
            transport = None
            try:
                transport = socket.create_connection((address, 443), min(4, _remaining(deadline)))
                self.sock = self._context.wrap_socket(transport, server_hostname=self.host)
                self.sock.settimeout(_remaining(deadline))
                return
            except (OSError, _FetchError):
                if transport is not None:
                    transport.close()
        raise _FetchError("Could not establish a verified HTTPS connection.")


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise _FetchError("The request timed out.")
    return seconds


def _public_addresses(host: str) -> list[str]:
    addresses = list(dict.fromkeys(
        info[4][0] for info in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ))
    for address in addresses:
        ip = ipaddress.ip_address(address)
        # Some Windows network tunnels synthesize these addresses. The fixed origins
        # still have to present a trusted TLS certificate for the requested hostname.
        if host in _ACADEMIC_ORIGINS and ip in _PROXY_ADDRESS_RANGE:
            continue
        if not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in address:
            raise _FetchError("The URL resolves to a non-public address.")
    if not addresses:
        raise _FetchError("The host has no public address.")
    return addresses


def _fetch(url: str, *, accept: str, maximum: int, deadline: float | None = None) -> bytes:
    if deadline is None:
        deadline = time.monotonic() + _FETCH_TIMEOUT
    for _ in range(5):
        try:
            _remaining(deadline)
            target = urlsplit(url)
            host = (target.hostname or "").encode("idna").decode("ascii").rstrip(".")
            if (
                target.scheme != "https" or not host or "%" in host
                or target.port not in (None, 443) or target.username is not None
                or target.password is not None
            ):
                raise _FetchError("Only public HTTPS URLs on port 443 are supported.")
            resource = target.path or "/"
            if target.query:
                resource += "?" + target.query
            addresses = _public_addresses(host)
            connection = _PublicHTTPSConnection(host, addresses, _remaining(deadline))
            try:
                connection.request("GET", resource, headers={
                    "Accept": accept,
                    "Accept-Encoding": "identity",
                    "User-Agent": _USER_AGENT,
                })
                with connection.getresponse() as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.getheader("Location")
                        if not location:
                            raise _FetchError("The server returned a redirect without a destination.")
                        url = urljoin(url, location)
                        continue
                    if response.status != 200:
                        raise _FetchError(f"The server returned HTTP {response.status}.")
                    length = response.getheader("Content-Length", "")
                    if length.isdecimal() and int(length) > maximum:
                        raise _FetchError("The server response exceeds the download size limit.")
                    content = bytearray()
                    while chunk := response.read1(min(65536, maximum + 1 - len(content))):
                        _remaining(deadline)
                        content.extend(chunk)
                        if len(content) > maximum:
                            raise _FetchError("The server response exceeds the download size limit.")
                    return bytes(content)
            finally:
                connection.close()
        except _FetchError:
            raise
        except (OSError, http.client.HTTPException, TypeError, ValueError):
            raise _FetchError("The HTTPS request failed or the address was invalid.") from None
    raise _FetchError("The server redirected too many times.")


def _query_json(endpoint: str, parameters: dict, *, deadline: float) -> dict:
    body = _fetch(
        f"{endpoint}?{urlencode(parameters)}", accept="application/json", maximum=_JSON_LIMIT, deadline=deadline,
    )
    try:
        result = json.loads(body)
        if isinstance(result, dict):
            return result
    except ValueError:
        pass
    raise _FetchError("The provider returned invalid JSON.")


def _plain(value: str | None, limit: int = 4000) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", value or "")).split())[:limit]


def _doi(value: str | None) -> str | None:
    value = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", (value or "").strip(), flags=re.I)
    return value.lower() if _DOI.fullmatch(value) else None


def _arxiv_pdf(doi: str | None, url: str | None) -> str | None:
    identifier = (doi or "").removeprefix("10.48550/arxiv.")
    if not re.fullmatch(_ARXIV_ID, identifier):
        try:
            target = urlsplit(url or "")
        except ValueError:
            return None
        if target.hostname not in {"arxiv.org", "www.arxiv.org"}:
            return None
        match = re.fullmatch(rf"/(?:abs|pdf)/({_ARXIV_ID})(?:\.pdf)?/?", target.path)
        if not match:
            return None
        identifier = match.group(1)
    return f"https://arxiv.org/pdf/{identifier}"


def _cc_license(license_record: dict) -> bool:
    try:
        url = urlsplit(license_record.get("URL", ""))
        if url.hostname not in {"creativecommons.org", "www.creativecommons.org"}:
            return False
        if not re.match(r"/(?:licenses/by(?:-sa|-nd|-nc(?:-sa|-nd)?)?|publicdomain/zero)/", url.path):
            return False
        start = license_record.get("start", {}).get("date-parts", [[1]])[0]
        start = [*start, 1, 1][:3]
        return date(*start) <= date.today()
    except (TypeError, ValueError, IndexError):
        return False


def _crossref(query: str, limit: int, *, deadline: float) -> list[dict]:
    result = _query_json(
        "https://api.crossref.org/works", {"query.bibliographic": query, "rows": limit}, deadline=deadline,
    )
    papers = []
    for item in result.get("message", {}).get("items", []):
        title = _plain(next(iter(item.get("title") or []), ""))
        if not title:
            continue
        doi = _doi(item.get("DOI"))
        url = f"https://doi.org/{quote(doi, safe='/')}" if doi else item.get("URL")
        pdf = _arxiv_pdf(doi, item.get("URL"))
        access = "arXiv public full text" if pdf else None
        licenses = [entry for entry in item.get("license", []) if _cc_license(entry)]
        for link in item.get("link", []):
            version_name = link.get("content-version")
            if (not pdf and link.get("content-type") == "application/pdf" and link.get("URL") and
                any(entry.get("content-version") == version_name for entry in licenses)):
                pdf = link["URL"]
                access = "Crossref record links a PDF of a Creative Commons version"
        date_parts = item.get("published", {}).get("date-parts") or [[]]
        papers.append({
            "title": title,
            "doi": doi,
            "url": url,
            "open_pdf_url": pdf,
            "year": next(iter(date_parts[0]), None),
            "authors": [" ".join(filter(None, (author.get("given"), author.get("family"))))
                        for author in item.get("author", [])],
            "abstract": _plain(item.get("abstract")) or None,
            "provider": "Crossref",
            "access_basis": access,
        })
    return papers


def _datacite(query: str, limit: int, *, deadline: float) -> list[dict]:
    kinds = "Preprint OR JournalArticle OR ConferencePaper OR Dissertation OR Report OR Text"
    result = _query_json("https://api.datacite.org/dois", {
        "query": f"({query}) AND types.resourceTypeGeneral:({kinds})",
        "page[size]": limit,
    }, deadline=deadline)
    papers = []
    for entry in result.get("data", []):
        item = entry.get("attributes", {})
        title = _plain(next(iter(item.get("titles") or []), {}).get("title"))
        doi = _doi(item.get("doi"))
        if not title or not doi:
            continue
        pdf = _arxiv_pdf(doi, item.get("url"))
        access = "arXiv public full text" if pdf else None
        if not pdf and any(_cc_license({"URL": rights.get("rightsUri") or ""})
                           for rights in item.get("rightsList") or []):
            pdf = next((url for url in item.get("contentUrl") or []
                        if urlsplit(url).path.lower().endswith(".pdf")), None)
            if pdf:
                access = "DataCite identifies a Creative Commons PDF"
        abstract = next((
            description.get("description") for description in item.get("descriptions") or []
            if description.get("descriptionType") == "Abstract"
        ), None)
        papers.append({
            "title": title,
            "doi": doi,
            "url": f"https://doi.org/{quote(doi, safe='/')}",
            "open_pdf_url": pdf,
            "year": item.get("publicationYear"),
            "authors": [creator["name"] for creator in item.get("creators") or [] if creator.get("name")],
            "abstract": _plain(abstract) or None,
            "provider": "DataCite",
            "access_basis": access,
        })
    return papers


def discover_papers(query: str, limit: int = 6, *, quick: bool = False) -> dict:
    """Query both indexes under a shared deadline and keep any available results."""
    query = query.strip()
    if not query or len(query) > 400:
        raise ValueError("Provide a scholarly search query of 1 to 400 characters.")
    limit = min(max(limit, 1), 20)
    deadline = time.monotonic() + (_QUICK_INDEX_TIMEOUT if quick else _FETCH_TIMEOUT)
    searches = {
        "Crossref": _INDEX_POOL.submit(_crossref, query, limit, deadline=deadline),
        "DataCite": _INDEX_POOL.submit(_datacite, query, limit, deadline=deadline),
    }
    done, pending = wait(searches.values(), timeout=max(0.0, deadline - time.monotonic()))
    for task in pending:
        task.cancel()
    results, failures = [], []
    # Iterate in provider order so response times never decide ranking or DOI merges.
    for provider, task in searches.items():
        if task not in done:
            failures.append({"provider": provider, "reason": "The index lookup timed out."})
            continue
        try:
            results.append(task.result())
        except _FetchError as exc:
            failures.append({"provider": provider, "reason": str(exc)})
        except (AttributeError, KeyError, TypeError, ValueError):
            failures.append({"provider": provider, "reason": "The provider returned unexpected metadata."})
    papers: dict[str, dict] = {}
    for pair in zip_longest(*results):
        for paper in pair:
            if paper is None:
                continue
            key = paper["doi"] or "".join(filter(str.isalnum, paper["title"].casefold()))
            saved = papers.setdefault(key, paper)
            if not saved["open_pdf_url"] and paper["open_pdf_url"]:
                saved.update(open_pdf_url=paper["open_pdf_url"], access_basis=paper["access_basis"])
            if not saved["abstract"]:
                saved["abstract"] = paper["abstract"]
    return {"query": query, "papers": list(papers.values())[:limit], "failures": failures}


def _stage(path: Path, content: bytes) -> Path:
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    return temporary


def _store_download(path: Path, data: bytes) -> None:
    temporary = _stage(path, data)
    try:
        if os.name == "nt":
            temporary.rename(path)
        else:
            os.link(temporary, path)
    except FileExistsError:
        if (
            path.is_symlink() or not path.is_file()
            or path.stat().st_size != len(data) or path.read_bytes() != data
        ):
            raise _FetchError("An existing workspace file conflicts with the downloaded PDF.") from None
    finally:
        temporary.unlink(missing_ok=True)


def _title_key(value: str) -> str:
    return "".join(filter(str.isalnum, unicodedata.normalize("NFKC", value).casefold()))


def _first_page_body(first_page: str) -> str:
    # PDF drawing order can put a two-column paper's title after all of its body text.
    references = re.search(
        r"^[ \t]*(?:(?:\d+(?:\.\d+)*[.)]?|[IVXL]+\.)[ \t]+)?"
        r"(?:references(?:[ \t]+and[ \t]+notes)?|bibliography|literature cited|参考文献|參考文獻)"
        r"[ \t]*[:：]?[ \t]*(?:\r?$|\[\d+\])",
        first_page, re.I | re.M,
    )
    return (first_page[:references.start()] if references else first_page).strip()


def _matches_pdf_title(reader, metadata: dict, title: str) -> bool:
    expected = _title_key(title)
    if not expected:
        return False
    observed = metadata.get("/Title")
    if isinstance(observed, str) and expected in _title_key(observed):
        return True
    try:
        frontmatter = _first_page_body(reader.pages[0].extract_text() or "")
    except Exception:
        return False
    return expected in _title_key(frontmatter)


def download_paper(root: Path, paper: dict) -> dict:
    """Try public full-text candidates, leaving an actionable result on failure."""
    from pypdf import PdfReader

    destination = Path(root).resolve()
    doi = _doi(paper.get("doi"))
    arxiv_pdf = _arxiv_pdf(doi, paper.get("url"))
    candidates = list(dict.fromkeys(
        url for url in (paper.get("open_pdf_url"), arxiv_pdf)
        if isinstance(url, str) and url
    ))
    reason = "No verified public PDF candidate was identified. Use the paper's landing page to obtain a copy."
    for url in candidates:
        try:
            data = _fetch(url, accept="application/pdf, application/octet-stream;q=0.8", maximum=_PDF_LIMIT)
            if not data.startswith(b"%PDF-"):
                raise _FetchError("The public URL did not return a PDF.")
            try:
                reader = PdfReader(io.BytesIO(data))
                if reader.is_encrypted or not len(reader.pages):
                    raise ValueError("empty or encrypted")
            except Exception:
                raise _FetchError("The PDF was unreadable, encrypted, or had no pages.") from None
            try:
                metadata = reader.metadata or {}
            except Exception:
                metadata = {}
            observed = _pdf_doi(metadata, ("/DOI", "/doi", "/Subject"))
            if doi and not observed:
                try:
                    first_page = reader.pages[0].extract_text() or ""
                except Exception:
                    first_page = ""
                observed = _declared_doi(first_page)
            if doi and observed and doi != observed:
                raise _FetchError("The DOI recorded in the PDF does not match the requested paper.")
            title = paper.get("title")
            if (
                not (doi and observed) and isinstance(title, str) and title.strip()
                and not (arxiv_pdf and arxiv_pdf == _arxiv_pdf(None, url))
                and not _matches_pdf_title(reader, metadata, title)
            ):
                raise _FetchError("The requested title could not be confirmed in the PDF. Check the paper manually.")
            digest = hashlib.sha256(data).hexdigest()
            path = destination / f"paper-{digest[:24]}.pdf"
            _store_download(path, data)
            return {"path": path.name, "status": "downloaded", "reason": "Verified a readable public PDF."}
        except _FetchError as exc:
            reason = str(exc)
        except OSError:
            reason = "The workspace could not save the downloaded PDF."
    return {"path": None, "status": "needs_manual", "reason": reason}


def _write_atomic(path: Path, content: bytes) -> None:
    temporary = _stage(path, content)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _pdf_doi(metadata: dict, fields: tuple[str, ...]) -> str | None:
    return next((match for field in fields if (match := _doi(str(metadata.get(field) or "")))), None)


def _declared_doi(first_page: str) -> str | None:
    declaration = re.search(
        rf"^\s*(?:doi:\s*|https?://(?:dx\.)?doi\.org/)({_DOI.pattern})\s*$",
        _first_page_body(first_page), re.I | re.M,
    )
    return _doi(declaration.group(1)) if declaration else None


def _pdf_details(path: Path) -> tuple[str | None, str | None, dict[str, str]]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(path)
        metadata = reader.metadata or {}
        raw_title = metadata.get("/Title")
        title = _plain(raw_title, 500) if isinstance(raw_title, str) else None
        doi = _pdf_doi(metadata, ("/DOI", "/doi", "/Subject"))
        pages = {}
        for number, page in enumerate(reader.pages, 1):
            try:
                page_text = (page.extract_text() or "").strip()
                if page_text:
                    pages[str(number)] = page_text
            except Exception:
                continue
        if not doi and pages.get("1"):
            doi = _declared_doi(pages["1"])
        return title or None, doi, pages
    except Exception:
        return None, None, {}


def _cache_is_current(record: dict, path: Path, pages: Path, root: Path, parser_version: str) -> bool:
    if (record.get("parser_version") != parser_version or
        record.get("markdown") != path.relative_to(root).as_posix() or
        record.get("pages") not in (None, pages.relative_to(root).as_posix())):
        return False
    try:
        return (
            path.is_file() and not path.is_symlink()
            and record.get("markdown_sha256") == _sha256(path)
            and (record["pages"] is None or (
                pages.is_file() and not pages.is_symlink() and record.get("pages_sha256") == _sha256(pages)
            ))
        )
    except (KeyError, OSError):
        return False


def _convert_markdown(source: Path) -> str:
    # MarkItDown's native dependencies initialize in a separate process so they
    # cannot block or write diagnostics into the long-lived MCP stdio transport.
    try:
        completed = subprocess.run(
            [sys.executable, "-I", "-X", "utf8", "-c", _MARKITDOWN_SCRIPT, str(source)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_MARKITDOWN_TIMEOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"MarkItDown did not finish within {_MARKITDOWN_TIMEOUT} seconds.") from None
    except OSError:
        raise ValueError("The MarkItDown conversion process could not be started.") from None
    if completed.returncode:
        raise ValueError(f"MarkItDown could not convert this PDF (exit code {completed.returncode}).")
    try:
        return completed.stdout.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise ValueError("MarkItDown returned output that was not valid UTF-8.") from None


def import_pdfs(root: Path, archive: Path, known: dict[str, dict]) -> tuple[list[dict], list[dict]]:
    """Convert each distinct root-level PDF with MarkItDown and retain its provenance."""
    root = Path(root).resolve()
    archive = Path(archive).resolve()
    if archive == root or not archive.is_relative_to(root):
        raise ValueError("The PDF archive must be inside the workspace.")
    cache = {record.get("sha256"): record for record in known.values()}
    parser_version = None
    records, failures = [], []
    seen = set()
    for source in sorted(root.iterdir(), key=lambda path: path.name.casefold()):
        if source.suffix.lower() != ".pdf" or not source.is_file():
            continue
        title, doi, frontmatter = None, None, None
        try:
            if source.is_symlink() or source.resolve().parent != root:
                raise ValueError("Place a regular PDF directly in the workspace.")
            with source.open("rb") as stream:
                if stream.read(5) != b"%PDF-":
                    raise ValueError("The file does not have a PDF header. Check that it is a real PDF.")
            sha256 = _sha256(source)
            if sha256 in seen:
                continue
            paper_id = "p-" + sha256
            if parser_version is None:
                parser_version = version("markitdown")
            version_directory = "markitdown-" + re.sub(r"[^a-zA-Z0-9._-]", "-", parser_version)
            directory = archive / "papers" / paper_id / version_directory
            if directory.resolve() != directory:
                raise ValueError("The paper archive directory must not contain a symbolic link.")
            markdown_path, pages_path = directory / "document.md", directory / "pages.json"
            cached = cache.get(sha256, {})
            if cached.get("id") == paper_id and _cache_is_current(
                cached, markdown_path, pages_path, root, parser_version,
            ):
                frontmatter = cached.get("frontmatter") or ""
                if cached.get("pages") and len(frontmatter) == 2400:
                    # Older imports truncated the first page, but kept its verified full text.
                    frontmatter = json.loads(pages_path.read_text("utf-8")).get("1", "")
                records.append({**cached, "filename": source.name,
                                "title": cached["title"] if cached.get("pdf_title") else source.stem,
                                "frontmatter": _first_page_body(frontmatter) or None})
                seen.add(sha256)
                continue
            title, doi, pages = _pdf_details(source)
            frontmatter = _first_page_body(pages.get("1", "")) or None
            markdown = _convert_markdown(source)
            if not markdown:
                raise ValueError("MarkItDown returned no text. A readable text PDF is needed.")
            if _sha256(source) != sha256:
                raise ValueError("The source file changed during conversion. Retry once it is stable.")
            directory.mkdir(parents=True, exist_ok=True)
            markdown_data = (markdown + "\n").encode("utf-8")
            _write_atomic(markdown_path, markdown_data)
            pages_data = json.dumps(pages, ensure_ascii=False).encode("utf-8")
            if pages:
                _write_atomic(pages_path, pages_data)
            records.append({
                "id": paper_id,
                "filename": source.name,
                "title": title or source.stem,
                "pdf_title": title,
                "doi": doi,
                "frontmatter": frontmatter,
                "markdown": markdown_path.relative_to(root).as_posix(),
                "pages": pages_path.relative_to(root).as_posix() if pages else None,
                "sha256": sha256,
                "parser": "markitdown",
                "parser_version": parser_version,
                "markdown_sha256": hashlib.sha256(markdown_data).hexdigest(),
                "pages_sha256": hashlib.sha256(pages_data).hexdigest() if pages else None,
            })
            seen.add(sha256)
        except (OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "The workspace could not read or archive this PDF."
            failures.append({
                "filename": source.name,
                "title": title,
                "doi": doi,
                "frontmatter": frontmatter,
                "reason": reason,
            })
    return records, failures


def _evidence_file(root: Path, path: str | None) -> Path | None:
    if not path:
        return None
    resolved = (root / path).resolve()
    return resolved if resolved.is_relative_to(root) and resolved.is_file() else None


def _snippet(text: str, terms: list[str], query: str) -> tuple[int, str] | None:
    text = " ".join(text.split())
    matches = [match for term in terms if (match := re.search(re.escape(term), text, flags=re.I))]
    if not matches:
        return None
    phrase = re.search(re.escape(query), text, flags=re.I)
    anchor = phrase or min(matches, key=lambda match: match.start())
    start = max(0, anchor.start() - 100)
    end = min(len(text), start + 295)
    snippet = ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return len(matches) + (len(terms) if phrase else 0), snippet


def search_pdfs(root: Path, records: list[dict], query: str, limit: int) -> list[dict]:
    """Find short local snippets, attaching PDF page numbers only when verified."""
    root = Path(root).resolve()
    query = " ".join(query.split())
    terms = list(dict.fromkeys(re.findall(r"[\u3400-\u9fff]+|[^\W_]+", query.casefold())))
    if not terms or limit <= 0:
        return []
    hits: list[tuple[int, dict]] = []
    for record in records:
        candidates = []
        pages_path = _evidence_file(root, record.get("pages"))
        if pages_path:
            try:
                pages = json.loads(pages_path.read_text(encoding="utf-8"))
                if isinstance(pages, dict):
                    for number, text in pages.items():
                        if re.fullmatch(r"[1-9][0-9]*", number) and isinstance(text, str):
                            result = _snippet(text, terms, query)
                            if result:
                                candidates.append((*result, f"PDF page {number}", "pdf_page"))
            except (OSError, ValueError):
                pass
        markdown = _evidence_file(root, record.get("markdown"))
        if not candidates and markdown:
            try:
                result = _snippet(markdown.read_text(encoding="utf-8"), terms, query)
                if result:
                    candidates.append((*result, None, "markitdown"))
            except (OSError, ValueError):
                pass
        for score, snippet, locator, basis in candidates:
            hits.append((score, {
                "source_id": record["id"],
                "filename": record["filename"],
                "title": record["title"],
                "doi": record.get("doi"),
                "locator": locator,
                "snippet": snippet,
                "basis": basis,
            }))
    hits.sort(key=lambda hit: hit[0], reverse=True)
    return [hit for _, hit in hits[: min(limit, 20)]]
