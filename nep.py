import os
import re
import time

import httpx
import requests
from bs4 import BeautifulSoup, Tag
from openrouter import OpenRouter
from openrouter.errors import NoResponseError, OpenRouterError

RATE_LIMIT_WINDOW_SECONDS = 60
MEMORY_FILE = "memory/url.txt"


def _strip(s: str | None) -> str:
    if s is None:
        return ""
    return re.sub(r"\s+", " ", s).strip()


def _extract_field(rows: list[str], prefix: str) -> str:
    match = next((r for r in rows if r.startswith(prefix)), "")
    return match[len(prefix):].strip() if match else ""


def fetch(nep_name: str) -> dict:
    """Fetch and parse the latest issue of a NEP report.

    Returns a dict with keys:
      - ``update``: issue date string from the page title
      - ``papers``: list of paper dicts
    """
    url = f"https://nep.repec.org/{nep_name}/latest"
    response = requests.get(url, timeout=30)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    title_tag = soup.find("title")
    update = re.sub(rf"{re.escape(nep_name)}\s*\|.*", "", title_tag.get_text()).strip() if title_tag else ""

    papers = [_parse_paper(li) for li in soup.select(".coblo_li")]
    return {"update": update, "papers": papers}


def _parse_paper(li: Tag) -> dict:
    head = li.find("div")
    a = head.find("a") if head else None
    title = _strip(a.get_text()) if a else ""
    url = a["href"] if a else ""

    rows = [_strip(tr.get_text()) for tr in li.find_all("tr")]
    return {
        "title": title,
        "authors": _extract_field(rows, "By:"),
        "created": _extract_field(rows, "Date:"),
        "abstract": _extract_field(rows, "Abstract:"),
        "url": url,
    }


def load_seen_urls(memory_file: str = MEMORY_FILE) -> set[str]:
    try:
        with open(memory_file) as f:
            return {line.strip() for line in f if line.strip()}
    except FileNotFoundError:
        return set()


def save_urls(urls: list[str], memory_file: str = MEMORY_FILE) -> None:
    os.makedirs(os.path.dirname(memory_file), exist_ok=True)
    with open(memory_file, "a") as f:
        for url in urls:
            f.write(url + "\n")


def deduplicate(papers: list[dict], memory_file: str = MEMORY_FILE) -> list[dict]:
    seen = load_seen_urls(memory_file)
    return [p for p in papers if p["url"] not in seen]


def post_to_slack(
    papers: list[dict],
    webhook_url: str,
    memory_file: str = MEMORY_FILE,
    wait_seconds: int = 2,
    rate_limit: int = 10,
) -> None:
    """Post papers to Slack, respecting rate limits.

    Saves each URL to the memory file immediately after a successful post
    so that a mid-run failure does not cause already-posted papers to be
    posted again on the next run.
    """
    n = len(papers)
    start = time.time()

    for i, paper in enumerate(papers, start=1):
        print(".", end="", flush=True)
        resp = requests.post(webhook_url, json=paper, timeout=10)

        if resp.status_code != 200 or not resp.json().get("ok"):
            raise RuntimeError(f"Slack error {resp.status_code}: {resp.text!r}")

        save_urls([paper["url"]], memory_file)

        if i % rate_limit == 0:
            elapsed = time.time() - start
            time.sleep(max(0.0, RATE_LIMIT_WINDOW_SECONDS - elapsed))
            start = time.time()
        elif i < n:
            time.sleep(wait_seconds)

    print()


DEFAULT_MODEL = "openai/gpt-6-luna-decisions"
QUESTION_NAME = "relevant"
OPENROUTER_TIMEOUT = 30  # seconds
RETRYABLE_STATUS = {408, 429}  # besides 5xx; other 4xx won't go away on retry


def create_openrouter_client(api_key: str) -> OpenRouter:
    """Create an OpenRouter client with SDK-level retries disabled (handled in classify_paper)."""
    return OpenRouter(api_key=api_key, timeout_ms=OPENROUTER_TIMEOUT * 1000, retry_config=None)


def _build_question(prompt: str) -> dict:
    """Wrap the user-defined prompt as a Yes/No "choice" question for the Decisions API."""
    return {
        "type": "choice",
        "instructions": prompt,
        "criteria": {
            "Yes": "The paper is relevant to the research area described in the instructions.",
            "No": "Anything else.",
        },
    }


def classify_paper(
    paper: dict,
    prompt: str,
    client: OpenRouter,
    model: str = DEFAULT_MODEL,
    max_retries: int = 5,
    backoff_factor: int = 5,
) -> bool:
    """Classify a paper with an OpenRouter decision model.

    The paper is sent as ``state`` together with a Yes/No "choice" question built
    from ``prompt``; the model returns the chosen option rather than generated text.
    Transient errors (5xx, 408, 429, network) are retried with exponential backoff
    (5s, 10s, 20s, 40s); other errors are raised.

    Returns:
        True if the paper is relevant, False otherwise.
    """
    state = f"Title: {paper['title']}\nAbstract: {paper['abstract']}"

    for attempt in range(max_retries):
        try:
            response = client.alpha.decisions.create(
                model=model,
                questions={QUESTION_NAME: _build_question(prompt)},
                state=state,
            )
            answer = response.answers[QUESTION_NAME].choice.strip().lower()
            if answer not in ("yes", "no"):
                raise ValueError(f"Unexpected choice: {answer!r}")
            return answer == "yes"

        except (OpenRouterError, NoResponseError, httpx.TransportError) as e:
            status = getattr(e, "status_code", None)
            retryable = status is None or status >= 500 or status in RETRYABLE_STATUS
            if not retryable or attempt == max_retries - 1:
                raise
            wait_time = backoff_factor * (2 ** attempt)
            print(f"  OpenRouter error ({status or type(e).__name__}), retry {attempt + 1}/{max_retries} in {wait_time}s...")
            time.sleep(wait_time)

    raise RuntimeError("unreachable")


def classify_papers(
    papers: list[dict],
    prompt: str,
    api_key: str,
    model: str = DEFAULT_MODEL,
) -> list[dict]:
    """Filter papers based on decision-model classification.

    Papers whose classification fails are kept (fail open).

    Args:
        papers: List of paper dicts.
        prompt: User-defined prompt describing the research area of interest.
        api_key: OpenRouter API key.
        model: OpenRouter decision model to use.

    Returns:
        List of papers that match the research area.
    """
    client = create_openrouter_client(api_key)
    relevant = []
    for paper in papers:
        try:
            if classify_paper(paper, prompt, client, model):
                relevant.append(paper)
                print(f"  [RELEVANT] {paper['title'][:60]}...")
            else:
                print(f"  [SKIPPED] {paper['title'][:60]}...")
        except Exception as e:
            print(f"  [ERROR] {paper['title'][:60]}... - {e}")
            relevant.append(paper)
    return relevant
