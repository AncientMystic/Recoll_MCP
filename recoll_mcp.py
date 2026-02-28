#!/usr/bin/env python3
# recoll_mcp.py -- reliable version with internal timeout and partial results
import os
import sys
import shutil
import subprocess
import getpass
import logging
import time
import concurrent.futures
import atexit
import re
from typing import List, Optional, Dict, Any

from mcp.server.fastmcp import FastMCP

# -------------------- Logging Setup --------------------
logging.basicConfig(
    filename=os.path.join(os.path.dirname(__file__), "recoll_mcp.log"),
    level=logging.DEBUG,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# -------------------- Configuration --------------------
mcp = FastMCP("recoll-search")
DEFAULT_LIMIT = 20
MAX_LIMIT = 200
MAX_CONTENT_CHARS = 3000
CONTENT_EXTRACTION_TIMEOUT = 10      # seconds per document
MAX_EXTRACTION_WORKERS = 2
SEARCH_TIMEOUT = 120                  # seconds for entire search (internal, not a wrapper)
MAX_CONTENT_RESULTS = 10               # max results when content requested

DEBUG = os.environ.get("RECOLL_MCP_DEBUG", "") == "1"

def log_err(*args, **kwargs):
    print(*args, file=sys.stderr, **kwargs)
    logger.error(" ".join(str(a) for a in args))

# -------------------- HTML Stripping --------------------
def strip_html(html_text: str) -> str:
    if not html_text:
        return ""
    text = re.sub(r'<[^>]+>', '', html_text)
    text = text.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>')
    text = text.replace('&quot;', '"').replace('&#39;', "'")
    text = re.sub(r'\s+', ' ', text).strip()
    return text

# -------------------- Recoll Python Bindings --------------------
HAS_RECOLL_PYTHON = False
try:
    from recoll import recoll, rclextract
    HAS_RECOLL_PYTHON = True
    logger.info("Recoll Python bindings loaded successfully")
except ImportError as e:
    logger.warning(f"Recoll Python bindings not found: {e}. Falling back to CLI.")
    recoll = None
    rclextract = None

# -------------------- Global Thread Pool --------------------
extraction_executor = concurrent.futures.ThreadPoolExecutor(
    max_workers=MAX_EXTRACTION_WORKERS,
    thread_name_prefix="recoll_extract"
)

def cleanup_executor():
    logger.info("Shutting down extraction executor...")
    extraction_executor.shutdown(wait=False)

atexit.register(cleanup_executor)

def extract_content_with_timeout(doc, ipath):
    start_extract = time.time()
    future = extraction_executor.submit(
        lambda: rclextract.Extractor(doc).textextract(ipath)
    )
    try:
        extracted = future.result(timeout=CONTENT_EXTRACTION_TIMEOUT)
        raw_content = extracted.text if extracted and hasattr(extracted, 'text') else ""
        content = strip_html(raw_content)
        elapsed = time.time() - start_extract
        logger.debug(f"Extraction for {doc.url} took {elapsed:.2f}s, length={len(content)}")
        return content
    except concurrent.futures.TimeoutError:
        elapsed = time.time() - start_extract
        logger.warning(f"Content extraction timed out after {elapsed:.2f}s for {doc.url}")
        return "[Content extraction timed out]"
    except Exception as e:
        elapsed = time.time() - start_extract
        logger.error(f"Error extracting content from {doc.url}: {e}", exc_info=True)
        return f"[Error extracting content: {e}]"

# -------------------- CLI Fallback --------------------
def find_recollq_cmd() -> Optional[List[str]]:
    for candidate in ("recollq", "recollq.exe"):
        if shutil.which(candidate):
            return [candidate]
    if shutil.which("wsl"):
        try:
            p = subprocess.run(["wsl", "which", "recollq"],
                               stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL,
                               text=True,
                               check=False)
            if p.returncode == 0 and p.stdout.strip():
                return ["wsl", "recollq"]
        except Exception as e:
            logger.debug(f"WSL check failed: {e}")
    return None

RECOLLQ_CMD = find_recollq_cmd()
logger.info(f"recollq command: {RECOLLQ_CMD}")

def _run_cmd(cmd: List[str]) -> dict:
    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
        return {"rc": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except FileNotFoundError as e:
        return {"rc": -1, "stdout": "", "stderr": str(e)}
    except Exception as e:
        return {"rc": -2, "stdout": "", "stderr": str(e)}

# -------------------- Core Query with Internal Timeout --------------------
def run_recoll_query(query: str, start: int, limit: int, include_content: bool = False) -> Dict[str, Any]:
    logger.info(f"run_recoll_query: query='{query}', start={start}, limit={limit}, include_content={include_content}")
    start_time = time.time()
    out = {
        "results": [],
        "recollq_found": bool(RECOLLQ_CMD),
        "recoll_python_available": HAS_RECOLL_PYTHON,
        "truncated": False,
        "start": start,
        "limit": limit,
        "total": None
    }
    limit = max(1, min(limit, MAX_LIMIT))
    start = max(0, start)

    if include_content and limit > MAX_CONTENT_RESULTS:
        logger.warning(f"Requested limit {limit} > MAX_CONTENT_RESULTS ({MAX_CONTENT_RESULTS}) with content. Capping to {MAX_CONTENT_RESULTS}.")
        limit = MAX_CONTENT_RESULTS

    # Use Python API if available
    if HAS_RECOLL_PYTHON:
        try:
            logger.debug("Connecting to Recoll via Python API...")
            db = recoll.connect()
            query_obj = db.query()
            logger.debug(f"Executing query: {query}")
            query_obj.execute(query, stemming=True)
            total = query_obj.rowcount if hasattr(query_obj, 'rowcount') else None
            out["total"] = total

            results = []
            count = 0
            skipped = 0
            search_start = time.time()
            for doc in query_obj:
                if skipped < start:
                    skipped += 1
                    continue
                if count >= limit:
                    break

                # Internal timeout check – stop if we've exceeded SEARCH_TIMEOUT
                elapsed_so_far = time.time() - search_start
                if elapsed_so_far > SEARCH_TIMEOUT:
                    logger.warning(f"Search exceeded {SEARCH_TIMEOUT}s after {count} results, stopping")
                    out["truncated"] = True
                    break

                count += 1
                path = doc.url.replace("file://", "", 1) if doc.url.startswith("file://") else doc.url
                title = doc.title.strip() if doc.title else os.path.basename(path)

                entry = {
                    "title": title,
                    "path": path,
                }
                if include_content:
                    content = extract_content_with_timeout(doc, doc.ipath)
                    if len(content) > MAX_CONTENT_CHARS:
                        content = content[:MAX_CONTENT_CHARS] + "... [truncated]"
                    entry["content"] = content
                results.append(entry)

            out["results"] = results
            out["count"] = len(results)
            out["method"] = "python_api"
            elapsed = time.time() - start_time
            logger.info(f"Python API returned {len(results)} results in {elapsed:.2f}s (total={total}, truncated={out['truncated']})")
            return out
        except Exception as e:
            logger.error(f"Python API error: {e}", exc_info=True)
            out["python_error"] = str(e)
            # fall through to CLI

    # Fallback to CLI
    if not RECOLLQ_CMD:
        out["error"] = "No Recoll backend available"
        logger.error(out["error"])
        return out

    cmd = RECOLLQ_CMD + ["-t", "-b", str(start), "-n", str(limit), query]
    out["cmd"] = cmd
    res = _run_cmd(cmd)
    out["rc"] = res["rc"]
    out["raw_stderr"] = res["stderr"]
    if res["rc"] != 0:
        out["error"] = f"recollq rc={res['rc']}: {res['stderr'].strip()}"
        logger.error(out["error"])
        return out

    parsed = []
    for line in res["stdout"].splitlines():
        if not line.strip():
            continue
        if "|" in line:
            uri, title = line.split("|", 1)
            path = uri.replace("file://", "", 1)
            parsed.append({
                "title": title.strip(),
                "path": path,
            })
        else:
            if line.startswith("file://"):
                path = line.replace("file://", "", 1)
                parsed.append({"title": "", "path": path})
            else:
                parsed.append({"title": line.strip(), "path": ""})

    out["results"] = parsed
    out["count"] = len(parsed)
    out["method"] = "cli"
    elapsed = time.time() - start_time
    logger.info(f"CLI fallback returned {len(parsed)} results in {elapsed:.2f}s")
    return out

# -------------------- MCP Tools --------------------
@mcp.tool()
def recoll_search(
    query: str,
    start: int = 0,
    limit: int = DEFAULT_LIMIT,
    include_content: bool = True
) -> dict:
    """
    Search the Recoll index with pagination.

    Args:
        query: The search terms (Recoll query syntax).
        start: Offset for pagination (0-based).
        limit: Maximum number of results to return (1-200). When include_content=True, limit is capped at 10.
        include_content: If True, include full document text.

    Returns:
        A dictionary with query, start, limit, count, total, results, and optional warning.
    """
    logger.info(f"recoll_search called: query='{query}', start={start}, limit={limit}, include_content={include_content}")
    try:
        if not isinstance(query, str):
            return {"error": "query must be a string"}
        if not query.strip():
            return {"query": query, "count": 0, "results": []}
        limit = int(limit) if isinstance(limit, (int, str)) and str(limit).isdigit() else DEFAULT_LIMIT
        start = int(start) if isinstance(start, (int, str)) and str(start).isdigit() else 0

        # Run the query directly (no outer timeout wrapper)
        resp = run_recoll_query(query, start, limit, include_content=include_content)

        payload = {
            "query": query,
            "start": start,
            "limit": limit,
            "count": resp.get("count", 0),
            "total": resp.get("total"),
            "results": resp.get("results", []),
            "recollq_found": resp.get("recollq_found", False),
            "recoll_python_available": resp.get("recoll_python_available", False)
        }
        if "error" in resp:
            payload["error"] = resp["error"]
        if resp.get("truncated"):
            payload["warning"] = f"Search took too long; only {resp.get('count',0)} of {resp.get('limit',0)} results are shown."
        if include_content and not HAS_RECOLL_PYTHON:
            payload["warning"] = "Content requested but Python bindings not available; only metadata returned."
        if DEBUG:
            payload["debug"] = {k: v for k, v in resp.items() if k not in ("results",)}
        logger.info(f"Search completed, returning {len(payload['results'])} results")
        return payload
    except Exception as e:
        logger.error(f"Unhandled exception in recoll_search: {e}", exc_info=True)
        return {"error": f"Internal server error: {str(e)}"}

@mcp.tool()
def recoll_debug(query: str = "psionics", limit: int = 10) -> dict:
    logger.info("recoll_debug called")
    try:
        payload = {}
        payload["recollq_cmd"] = RECOLLQ_CMD or []
        payload["recoll_python_available"] = HAS_RECOLL_PYTHON
        payload["sys_executable"] = sys.executable
        payload["cwd"] = os.getcwd()
        payload["user"] = getpass.getuser()
        keys_of_interest = ["HOME", "USERPROFILE", "XDG_CONFIG_HOME", "RECOLL_DIR", "RECOLL_INDEX", "WSLENV"]
        env_snip = {k: os.environ.get(k, "") for k in keys_of_interest}
        payload["env_snip"] = env_snip

        which_map = {}
        for candidate in ("recollq", "recollq.exe", "wsl", "python"):
            which_map[candidate] = shutil.which(candidate) or ""
        payload["which_on_host"] = which_map

        payload["query_run"] = run_recoll_query(query, start=0, limit=limit, include_content=False)

        if RECOLLQ_CMD and RECOLLQ_CMD[0] == "wsl":
            payload["wsl_checks"] = {
                "which_recollq_in_wsl": _run_cmd(["wsl", "which", "recollq"]),
                "recollq_version": _run_cmd(["wsl", "recollq", "-V"]),
                "recollindex_run": _run_cmd(["wsl", "recollindex", "-v"]),
            }
        else:
            payload["native_checks"] = {}
            for candidate in ("recollq", "recollq.exe"):
                if shutil.which(candidate):
                    payload["native_checks"][candidate] = _run_cmd([candidate, "-V"])

        logger.info("recoll_debug completed")
        return payload
    except Exception as e:
        logger.error(f"Unhandled exception in recoll_debug: {e}", exc_info=True)
        return {"error": f"Internal server error: {str(e)}"}

if __name__ == "__main__":
    if DEBUG:
        log_err("RECOLL_MCP_DEBUG=1 active")
    logger.info("Starting MCP server")
    try:
        mcp.run()
    except Exception as e:
        logger.critical(f"MCP server crashed: {e}", exc_info=True)
        raise