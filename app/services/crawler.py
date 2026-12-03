from __future__ import annotations

import asyncio
import hashlib
import json
import re
import ssl
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
import trafilatura
from bs4 import BeautifulSoup
from rapidfuzz import fuzz

from app.config import Settings
from app.database import Database
from app.sections import (
    SiteListing,
    is_excluded_title,
    is_excluded_url,
    public_article_url,
    publisher_for,
)
from app.services.images import collect_article_images


MATCH_MODES = ("any", "all")


@dataclass(frozen=True)
class SearchSpec:
    """검색 조건. 관리자 페이지에서 고른 키워드가 그대로 들어온다."""

    keywords: tuple[str, ...]
    exclude_keywords: tuple[str, ...] = ()
    # 지정하면 이 도메인에서 나온 기사만 남긴다(방송소식처럼 매체를 한정할 때).
    sites: tuple[str, ...] = ()
    # 따로 한 번 더 훑고 목록 위쪽에 둘 매체. 다른 매체 기사도 그대로 남는다.
    preferred_sites: tuple[str, ...] = ()
    match_mode: str = "any"

    @classmethod
    def from_job(cls, job: dict[str, Any]) -> "SearchSpec":
        return cls(
            keywords=tuple(job["keywords"]),
            exclude_keywords=tuple(job.get("exclude_keywords") or ()),
            sites=tuple(job.get("sites") or ()),
            preferred_sites=tuple(job.get("preferred_sites") or ()),
            match_mode=job.get("match_mode", "any"),
        )

    @staticmethod
    def _site_clause(sites: tuple[str, ...]) -> str:
        joined = " OR ".join(f"site:{site}" for site in sites)
        return joined if len(sites) == 1 else f"({joined})"

    @property
    def keyword_clause(self) -> str:
        quoted = [f'"{keyword}"' for keyword in self.keywords]
        if self.match_mode == "all":
            included = " ".join(quoted)
        else:
            included = quoted[0] if len(quoted) == 1 else "(" + " OR ".join(quoted) + ")"
        excluded = " ".join(f'-"{keyword}"' for keyword in self.exclude_keywords)
        return f"{included} {excluded}".strip()

    @property
    def queries(self) -> list[str]:
        """실제로 던질 검색식들.

        Google 뉴스는 한 검색에 100건까지만 돌려준다. 우선 매체를 지정한 갈래는
        그 매체만 좁혀 한 번 더 훑어야 지역지 기사가 상위 100건에 밀려 사라지지 않는다.
        """
        found = [self.query]
        if self.preferred_sites:
            found.insert(0, f"{self._site_clause(self.preferred_sites)} {self.keyword_clause}".strip())
        return found

    def is_preferred(self, url: str) -> bool:
        host = urlparse(url).netloc.lower().split(":")[0]
        return any(host == site or host.endswith(f".{site}") for site in self.preferred_sites)

    @property
    def query(self) -> str:
        sites = self._site_clause(self.sites) if self.sites else ""
        return " ".join(part for part in (sites, self.keyword_clause) if part).strip()

    def matches_site(self, url: str) -> bool:
        """매체를 한정한 갈래에서, 실제로 그 매체가 낸 기사인지 확인한다."""
        if not self.sites:
            return True
        host = urlparse(url).netloc.lower().split(":")[0]
        return any(host == site or host.endswith(f".{site}") for site in self.sites)


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", unescape(value)).lower()
    value = re.sub(r"[^\w가-힣]+", " ", value)
    return re.sub(r"\s+", " ", value).strip()


def match_keywords(spec: SearchSpec, text: str) -> list[str] | None:
    """조건을 만족하면 실제로 걸린 키워드를, 아니면 None을 돌려준다.

    RSS 색인은 검색어와 무관한 기사도 섞어 주므로, 원문 본문까지 받아 본 뒤
    여기서 한 번 더 걸러야 "해당되는 내용의 기사만" 남는다.
    """
    haystack = normalize_text(text)
    for keyword in spec.exclude_keywords:
        needle = normalize_text(keyword)
        if needle and needle in haystack:
            return None
    matched = [keyword for keyword in spec.keywords if normalize_text(keyword) in haystack]
    if not matched:
        return None
    if spec.match_mode == "all" and len(matched) != len(spec.keywords):
        return None
    return matched


def clean_html(value: str) -> str:
    return BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True)


def parse_entry_datetime(entry: Any, timezone) -> datetime | None:
    raw = entry.get("published") or entry.get("updated")
    if raw:
        try:
            parsed = parsedate_to_datetime(raw)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed.astimezone(timezone)
        except (TypeError, ValueError, IndexError):
            pass
    parsed_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed_struct:
        return datetime(*parsed_struct[:6], tzinfo=UTC).astimezone(timezone)
    return None


def source_name(entry: Any) -> str:
    source = entry.get("source")
    if source:
        source_title = source.get("title") if hasattr(source, "get") else str(source)
        if source_title:
            return clean_html(source_title)
    title = clean_html(entry.get("title", ""))
    # Google News usually provides only a title when a source element is missing.
    if " - " in title:
        return title.rsplit(" - ", 1)[-1]
    return urlparse(entry.get("link", "")).netloc or "알 수 없는 출처"


def source_title(entry: Any) -> str:
    title = clean_html(entry.get("title", ""))
    if " - " in title and entry.get("source"):
        return title.rsplit(" - ", 1)[0]
    return title


META_CHARSET = re.compile(rb"""charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.IGNORECASE)


def decode_html(response: httpx.Response) -> str:
    """받아 온 페이지를 그 페이지의 실제 인코딩으로 읽는다.

    지역 매체 상당수가 EUC-KR을 쓰면서 charset을 헤더가 아닌 <meta> 태그에만
    적어 둔다. 그때 httpx는 UTF-8로 넘겨짚어 본문이 통째로 깨진다.
    """
    raw = response.content
    if not raw:
        return ""

    candidates: list[str] = []
    if response.charset_encoding:
        candidates.append(response.charset_encoding)
    declared = META_CHARSET.search(raw[:4096])
    if declared:
        candidates.append(declared.group(1).decode("ascii", "ignore"))
    # cp949는 euc-kr을 품는다. 확장 글자가 섞여도 이쪽으로 읽힌다.
    candidates += ["utf-8", "cp949"]

    seen: set[str] = set()
    for name in candidates:
        key = name.lower().replace("_", "-")
        if key in {"euc-kr", "ks-c-5601-1987", "ksc5601"}:
            key = "cp949"
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            return raw.decode(key)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


GOOGLE_NEWS_HOST = "news.google.com"
GOOGLE_BATCH_URL = "https://news.google.com/_/DotsSplashUi/data/batchexecute"

# 본문 추출이 이만큼도 안 나오면 로그인·차단 안내문일 가능성이 높다. 그럴 때는
# RSS 요약을 그대로 남긴다.
MIN_EXTRACTED_LENGTH = 120


def is_google_news(url: str) -> bool:
    return urlparse(url).netloc.endswith(GOOGLE_NEWS_HOST)


def _google_article_tokens(html: str) -> tuple[str, str, str] | None:
    values = []
    for attribute in ("data-n-a-id", "data-n-a-sg", "data-n-a-ts"):
        found = re.search(rf'{attribute}="([^"]+)"', html)
        if not found:
            return None
        values.append(found.group(1))
    return values[0], values[1], values[2]


async def resolve_google_news_url(client: httpx.AsyncClient, html: str) -> str | None:
    """Google 뉴스 중간 페이지에서 언론사 원문 주소를 얻는다.

    RSS의 `news.google.com/rss/articles/...` 링크는 서버 리다이렉트가 아니라
    자바스크립트 안내 페이지라서, 그대로 받으면 제목만 남고 본문이 사라진다.
    """
    tokens = _google_article_tokens(html)
    if not tokens:
        return None
    article_id, signature, timestamp = tokens
    try:
        request = json.dumps(
            [
                "garturlreq",
                [
                    ["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1,
                     None, None, None, None, None, 0, 1],
                    "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0,
                ],
                article_id,
                int(timestamp),
                signature,
            ]
        )
        response = await client.post(
            GOOGLE_BATCH_URL,
            data={"f.req": json.dumps([[["Fbv4je", request, None, "generic"]]])},
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"},
        )
        if not response.is_success:
            return None
        for row in json.loads(response.text.split("\n", 1)[-1]):
            if len(row) > 2 and isinstance(row[2], str) and "garturlres" in row[2]:
                resolved = json.loads(row[2])[1]
                return resolved if isinstance(resolved, str) else None
    except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError):
        return None
    return None


# 본문 사이에 끼어드는 광고 자리표시 문구. 짧은 단독 줄일 때만 지운다.
AD_PLACEHOLDER = re.compile(
    r"^\s*(광고\s*(를)?\s*(불러오는\s*중|로딩|영역)?\s*[.…]*|advertisement|sponsored\s*content)\s*$",
    re.IGNORECASE,
)


def strip_ad_lines(text: str) -> str:
    kept = [line for line in text.splitlines() if not AD_PLACEHOLDER.match(line.strip()[:40])]
    return "\n".join(kept)


def extract_article_text(html: str) -> str:
    extracted = trafilatura.extract(
        html,
        output_format="txt",
        include_comments=False,
        include_tables=True,
        favor_precision=True,
    )
    if extracted and len(extracted.strip()) >= 80:
        return extracted.strip()

    soup = BeautifulSoup(html, "html.parser")
    for element in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        element.decompose()
    main = soup.find("article") or soup.find("main") or soup.body or soup
    return main.get_text("\n", strip=True)


DATE_META_KEYS = (
    "article:published_time",
    "og:article:published_time",
    "article:modified_time",
    "datePublished",
    "date",
    "pubdate",
    "sailthru.date",
)


def _meta_value(soup: BeautifulSoup, key: str) -> str:
    pattern = re.compile(f"^{re.escape(key)}$", re.IGNORECASE)
    for attribute in ("property", "name", "itemprop"):
        tag = soup.find("meta", attrs={attribute: pattern})
        if tag and tag.get("content"):
            return str(tag["content"]).strip()
    return ""


KOREAN_DATE = re.compile(
    r"(\d{4})[.\-/년]\s*(\d{1,2})[.\-/월]\s*(\d{1,2})일?"
    r"(?:\D{0,4}(\d{1,2}):(\d{2}))?"
)


def parse_datetime_text(raw: str, timezone) -> datetime | None:
    """기사 페이지에 적힌 발행 시각 문자열을 시각으로 바꾼다."""
    raw = (raw or "").strip()
    if not raw:
        return None

    candidates = [raw.replace("Z", "+00:00")]
    # 국내 언론사는 "2026.08.31 14:20"처럼 점을 찍어 적는 곳이 많다.
    korean = KOREAN_DATE.search(raw)
    if korean:
        year, month, day, hour, minute = korean.groups()
        candidates.append(
            f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
            f"T{int(hour or 0):02d}:{int(minute or 0):02d}:00"
        )

    for candidate in candidates:
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone)
        return parsed.astimezone(timezone)

    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone)
    return parsed.astimezone(timezone)


TITLE_TAIL = re.compile(r"\s*[|>]\s*|\s+-\s+(?=[^-]{2,20}$)")
# 제목 끝에 붙은 매체 이름. "기사 제목 - 군산신문"의 뒷부분을 집는다.
TITLE_PUBLISHER = re.compile(r"[|>\-–]\s*([^|>\-–]{2,20}?)\s*$")
# 본문 위쪽의 "입력 2026.08.29 17:59" 같은 표기.
LABELED_DATE = re.compile(
    r"(?:입력|등록|송고|작성|승인|발행|기사입력)\s*[:]?\s*"
    r"(\d{4}[.\-/년]\s*\d{1,2}[.\-/월]\s*\d{1,2}일?(?:\D{0,4}\d{1,2}:\d{2})?)"
)
PLAIN_DATE_TIME = re.compile(r"\d{4}[.\-/년]\s*\d{1,2}[.\-/월]\s*\d{1,2}일?\D{0,4}\d{1,2}:\d{2}")


def _title_publisher(raw_title: str) -> str:
    match = TITLE_PUBLISHER.search(clean_html(raw_title))
    if not match:
        return ""
    tail = match.group(1).strip()
    # 제목 조각이 아니라 매체 이름인지 대충 가늠한다. 띄어쓰기가 거의 없다.
    return tail if tail and tail.count(" ") <= 1 else ""


def _trafilatura_metadata(html: str, url: str) -> dict[str, str]:
    try:
        found = trafilatura.extract_metadata(html, default_url=url)
    except Exception:  # noqa: BLE001 - 지면이 이상해도 나머지 방법으로 계속 간다
        return {}
    if not found:
        return {}
    values = found.as_dict()
    return {
        "title": (values.get("title") or "").strip(),
        "date": (values.get("date") or "").strip(),
    }


# "최종업데이트 2026년 09월 03일(목) 10:43"처럼 지면 전체에 찍히는 시각이 있다.
# 기사 발행 시각이 아니므로 건너뛴다.
SITE_STAMP = ("업데이트", "최종수정", "현재", "오늘")


def _plain_datetime_in_text(text: str, timezone) -> datetime | None:
    """지면에 그대로 찍힌 발행 시각을 찾는다. 사이트 전체 시각 표기는 건너뛴다."""
    for match in PLAIN_DATE_TIME.finditer(text):
        lead = text[max(0, match.start() - 20):match.start()]
        if any(word in lead for word in SITE_STAMP):
            continue
        parsed = parse_datetime_text(match.group(0), timezone)
        if parsed:
            return parsed
    return None


def _recent_only(parsed: datetime | None, timezone) -> datetime | None:
    """창간 연도처럼 엉뚱한 날짜를 거른다. 최근 두 달 안쪽만 받아들인다."""
    if not parsed:
        return None
    now = datetime.now(UTC).astimezone(timezone)
    if timedelta(0) <= now - parsed <= timedelta(days=60):
        return parsed
    return None


def _recent_date_in_text(text: str, timezone) -> datetime | None:
    """시각 표기가 아예 없을 때, 지면 위쪽에 적힌 날짜를 마지막으로 찾아본다."""
    for match in KOREAN_DATE.finditer(text):
        parsed = _recent_only(parse_datetime_text(match.group(0), timezone), timezone)
        if parsed:
            return parsed
    return None


def is_article_title(title: str, publisher: str) -> bool:
    """기사 제목처럼 보이는지.

    게시판이나 목록 지면을 잘못 집으면 제목 자리에 신문 이름만 남는다.
    그런 것은 보도자료가 아니므로 수집하지 않는다.
    """
    cleaned = (title or "").strip()
    if len(cleaned) < 8 or is_excluded_title(cleaned):
        return False
    return normalize_text(cleaned) != normalize_text(publisher or "")


def _longest_heading(soup: BeautifulSoup) -> str:
    """지면에서 기사 제목으로 보이는 가장 긴 머리글."""
    best = ""
    for tag in soup.find_all(["h1", "h2"]):
        text = clean_html(tag.get_text(" ", strip=True))
        if 10 <= len(text) <= 120 and len(text) > len(best):
            best = text
    return best


def page_metadata(html: str, url: str, timezone) -> dict[str, Any]:
    """원문 페이지에서 제목, 매체, 발행 시각을 읽어 낸다."""
    soup = BeautifulSoup(html or "", "html.parser")
    document_title = clean_html(soup.title.string) if soup.title and soup.title.string else ""

    publisher = (
        publisher_for(url)
        or clean_html(_meta_value(soup, "og:site_name"))
        or clean_html(_meta_value(soup, "publisher"))
        or _title_publisher(document_title)
        or re.sub(r"^www\.", "", urlparse(url).netloc)
    )

    # 지역 매체 중에는 <title>에 기사 제목 대신 신문 이름만 적어 두는 곳이 있다.
    # trafilatura는 그런 지면에서도 본문 머리의 제목을 잘 찾아낸다.
    extracted = _trafilatura_metadata(html, url)

    title = (
        _meta_value(soup, "og:title")
        or _meta_value(soup, "twitter:title")
        or extracted.get("title", "")
        or document_title
    )
    if not title:
        heading = soup.find(["h1", "h2"])
        title = heading.get_text(" ", strip=True) if heading else ""
    title = clean_html(title)
    # 제목 뒤에 "- 매체명"이 따라붙는다. 제목이 너무 짧아지지 않을 때만 떼어 낸다.
    if len(title) > 20:
        title = TITLE_TAIL.split(title)[0].strip() or title
    title = title.strip(" -–|>")
    # 방송사 지면은 <title>에 방송사 이름이나 표어만 넣어 두는 곳이 있다.
    if len(title) < 10 or "::" in title or title == publisher:
        title = _longest_heading(soup) or title

    published_at = None
    for key in DATE_META_KEYS:
        published_at = parse_datetime_text(_meta_value(soup, key), timezone)
        if published_at:
            break
    if not published_at:
        time_tag = soup.find("time")
        if time_tag:
            raw = time_tag.get("datetime") or time_tag.get_text(" ", strip=True)
            published_at = parse_datetime_text(str(raw), timezone)
    if not published_at:
        # 시각을 메타 태그에 적지 않는 지역 매체가 많다. 지면에 찍힌 표기를 읽는다.
        text = soup.get_text(" ", strip=True)[:6000]
        labeled = LABELED_DATE.search(text)
        if labeled:
            published_at = parse_datetime_text(labeled.group(1), timezone)
        if not published_at:
            published_at = _plain_datetime_in_text(text, timezone)
        if not published_at:
            # trafilatura가 창간일 같은 옛 날짜를 집어 오는 지면도 있다.
            published_at = _recent_only(
                parse_datetime_text(extracted.get("date", ""), timezone), timezone
            )
        if not published_at:
            published_at = _recent_date_in_text(text[:2000], timezone)

    return {
        "title": title,
        "publisher": publisher,
        "published_at": published_at,
    }


async def fetch_linked_article(
    client: httpx.AsyncClient,
    url: str,
    *,
    job_id: str,
    report_date: str,
    timezone,
) -> dict[str, Any]:
    """관리자가 붙여 넣은 주소 하나를 기사 한 건으로 만든다.

    검색으로 찾은 기사와 달리 키워드 조건과 매체 제한을 따지지 않는다.
    관리자가 직접 고른 기사이므로 그 판단을 그대로 따른다.
    """
    response = await client.get(url)
    response.raise_for_status()
    resolved_url = str(response.url)
    html = decode_html(response)

    if is_google_news(resolved_url):
        publisher_url = await resolve_google_news_url(client, html)
        if not publisher_url:
            raise ValueError("구글 뉴스 주소에서 원문을 찾지 못했습니다. 원문 주소를 붙여 넣어 주세요.")
        response = await client.get(publisher_url)
        response.raise_for_status()
        resolved_url = str(response.url)
        html = decode_html(response)

    metadata = page_metadata(html, resolved_url, timezone)
    if not metadata["title"]:
        raise ValueError("기사 제목을 찾지 못했습니다. 기사 본문 주소가 맞는지 확인해 주세요.")

    content = await asyncio.to_thread(extract_article_text, html)
    content = re.sub(r"\n{3,}", "\n\n", strip_ad_lines(content)).strip()
    published_at = metadata["published_at"] or datetime.now(UTC).astimezone(timezone)

    # 화면에 실을 주소로 저장한다(군산미래신문은 일반 포트로 열리는 모바일 주소).
    public_url = public_article_url(resolved_url)
    article_id = hashlib.sha256(f"{job_id}|{public_url}".encode("utf-8")).hexdigest()[:32]
    signature = normalize_text(f"{metadata['title']} {content[:1200]}")
    return {
        "id": article_id,
        "job_id": job_id,
        "report_date": report_date,
        "title": metadata["title"],
        "publisher": metadata["publisher"],
        "source_url": public_url,
        "published_at": published_at.isoformat(),
        "scraped_at": datetime.now(UTC).isoformat(),
        "summary": content[:280],
        "content": content or metadata["title"],
        "content_hash": hashlib.sha256(signature.encode("utf-8")).hexdigest(),
        "matched_keywords": [],
        "preferred": 0,
        "manual": 1,
        "duplicate_of": None,
        "images": [],
    }


def typed_article(
    url: str,
    *,
    title: str,
    published_at: datetime,
    publisher: str,
    job_id: str,
    report_date: str,
    content: str = "",
) -> dict[str, Any]:
    """관리자가 제목·시각(과 본문)을 직접 적어 넣은 기사 한 건.

    이 PC에서 원문을 열 수 없는 지면(접속이 막힌 금강방송 등)을 위한 통로다.
    원문을 읽지 않으므로 본문을 적지 않았으면 본문 자리에 제목을 둔다.
    본문은 중복 판정과 AI 브리핑에만 쓰이고 공개 화면에는 나가지 않는다.
    """
    content = re.sub(r"\n{3,}", "\n\n", (content or "").replace("\r\n", "\n")).strip()
    public_url = public_article_url(url)
    article_id = hashlib.sha256(f"{job_id}|{public_url}".encode("utf-8")).hexdigest()[:32]
    signature = normalize_text(f"{title} {content[:1200]}")
    return {
        "id": article_id,
        "job_id": job_id,
        "report_date": report_date,
        "title": title,
        "publisher": publisher,
        "source_url": public_url,
        "published_at": published_at.isoformat(),
        "scraped_at": datetime.now(UTC).isoformat(),
        "summary": content[:280] or title,
        "content": content or title,
        "content_hash": hashlib.sha256(signature.encode("utf-8")).hexdigest(),
        "matched_keywords": [],
        "preferred": 0,
        "manual": 1,
        "duplicate_of": None,
        "images": [],
    }


class GoogleNewsRssCollector:
    """RSS로 후보를 찾고, 원문 페이지에서 본문을 추출한다.

    RSS 발견 결과는 검색 엔진 색인에 좌우된다. 완전성을 요구하는 운영 환경에서는
    언론사 공식 RSS/API 어댑터를 이 클래스와 함께 추가해야 한다.
    """

    def __init__(self, settings: Settings):
        self.settings = settings

    async def collect(
        self,
        spec: SearchSpec,
        *,
        job_id: str,
        start: datetime,
        end: datetime,
        media_dir: Path | None = None,
    ) -> list[dict[str, Any]]:
        if not self.settings.rss_enabled or not spec.keywords:
            return []

        # Google News' day-based query syntax cannot express 05:00. Fetch the
        # whole final calendar day and apply the exact KST range below.
        query_end = end.date() + timedelta(days=1)
        window = f"after:{start.date().isoformat()} before:{query_end.isoformat()}"
        headers = {"User-Agent": self.settings.user_agent}
        timeout = httpx.Timeout(self.settings.request_timeout_seconds)
        async with httpx.AsyncClient(headers=headers, timeout=timeout, follow_redirects=True) as client:
            entries: dict[str, Any] = {}
            for query in spec.queries:
                response = await client.get(
                    "https://news.google.com/rss/search",
                    params={"q": f"{query} {window}", "hl": "ko", "gl": "KR", "ceid": "KR:ko"},
                )
                response.raise_for_status()
                feed = await asyncio.to_thread(feedparser.parse, response.content)
                # 검색식이 여러 개면 같은 기사가 겹친다. 링크 기준으로 한 번만 담는다.
                for entry in feed.entries:
                    entries.setdefault(entry.get("link", ""), entry)

            tasks = [
                self._build_article(client, entry, spec, job_id, start, end, media_dir)
                for entry in entries.values()
            ]
            built = await asyncio.gather(*tasks, return_exceptions=True)

        articles: list[dict[str, Any]] = []
        for candidate in built:
            if isinstance(candidate, dict):
                articles.append(candidate)
        return articles

    async def _build_article(
        self,
        client: httpx.AsyncClient,
        entry: Any,
        spec: SearchSpec,
        job_id: str,
        start: datetime,
        end: datetime,
        media_dir: Path | None,
    ) -> dict[str, Any] | None:
        published_at = parse_entry_datetime(entry, self.settings.timezone)
        if not published_at or not (start <= published_at < end):
            return None

        title = source_title(entry)
        original_url = entry.get("link", "")
        if not title or not original_url:
            return None

        summary = clean_html(entry.get("summary", ""))
        resolved_url = original_url
        content = summary
        article_html = ""
        try:
            response = await client.get(original_url)
            resolved_url = str(response.url)
            html = decode_html(response) if response.is_success else ""

            if html and is_google_news(resolved_url):
                publisher_url = await resolve_google_news_url(client, html)
                if publisher_url:
                    article_response = await client.get(publisher_url)
                    resolved_url = str(article_response.url)
                    html = decode_html(article_response) if article_response.is_success else ""

            if html and not is_google_news(resolved_url):
                article_html = html
                extracted = await asyncio.to_thread(extract_article_text, html)
                if len(extracted) >= MIN_EXTRACTED_LENGTH:
                    content = extracted
        except httpx.HTTPError:
            # A paywall or a transient failure should not erase a valid RSS candidate.
            pass

        # 매체를 한정한 갈래에서는 실제 원문 주소로 한 번 더 확인한다.
        # Google의 site: 검색만 믿으면 다른 매체의 전재 기사가 섞일 수 있다.
        if not spec.matches_site(resolved_url):
            return None

        # 게시판·검색 결과처럼 기사가 아닌 지면은 검색 색인에도 올라온다.
        publisher = publisher_for(resolved_url) or source_name(entry)
        if is_excluded_url(resolved_url) or not is_article_title(title, publisher):
            return None

        content = re.sub(r"\n{3,}", "\n\n", strip_ad_lines(content)).strip()
        matched = match_keywords(spec, f"{title} {summary} {content[:4000]}")
        if matched is None:
            return None

        # 화면에 실을 주소로 저장한다(군산미래신문은 일반 포트로 열리는 모바일 주소).
        public_url = public_article_url(resolved_url)
        article_id = hashlib.sha256(f"{job_id}|{public_url}".encode("utf-8")).hexdigest()[:32]

        # 키워드 검증을 통과한 기사만 이미지를 내려받는다.
        images: list[dict[str, Any]] = []
        if media_dir is not None and article_html:
            images = await collect_article_images(
                client,
                html=article_html,
                base_url=resolved_url,
                article_id=article_id,
                destination=media_dir,
            )

        signature = normalize_text(f"{title} {summary} {content[:1200]}")
        return {
            "id": article_id,
            "job_id": job_id,
            "report_date": end.date().isoformat(),
            "title": title,
            # RSS가 이름 대신 호스트만 줄 때가 있다. 아는 매체면 제 이름으로 적는다.
            "publisher": publisher,
            "source_url": public_url,
            "published_at": published_at.isoformat(),
            "scraped_at": datetime.now(UTC).isoformat(),
            "summary": summary,
            "content": content or summary or title,
            "content_hash": hashlib.sha256(signature.encode("utf-8")).hexdigest(),
            "matched_keywords": matched,
            "preferred": 1 if spec.is_preferred(resolved_url) else 0,
            "duplicate_of": None,
            "images": images,
        }


PHP_SESSION = re.compile(r"[?&]PHPSESSID=[^&]*", re.IGNORECASE)
# 목록 한 장에서 이만큼까지만 본문을 확인한다. 지역지는 하루 20건 안팎을 낸다.
LISTING_ARTICLE_LIMIT = 45


def listing_article_urls(html: str, listing: SiteListing, base_url: str) -> list[str]:
    """목록 페이지에서 기사 주소만 골라낸다. 차례는 그대로 둔다."""
    soup = BeautifulSoup(html or "", "html.parser")
    found: list[str] = []
    seen: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"]
        if listing.article_mark not in href or is_excluded_url(href):
            continue
        absolute = PHP_SESSION.sub("", urljoin(base_url, href)).rstrip("?&")
        if absolute in seen:
            continue
        seen.add(absolute)
        found.append(absolute)
    return found


class SiteListingCollector:
    """지역지 목록 페이지를 직접 읽어 기사를 모은다.

    Google 뉴스는 군산 지역지를 거의 색인하지 않는다. 검색만으로는 정작 필요한
    기사가 빠지므로, 이 신문들은 지면 목록을 직접 훑는다.
    """

    def __init__(self, settings: Settings):
        self.settings = settings

    async def collect(
        self,
        listings: tuple[SiteListing, ...],
        spec: SearchSpec,
        *,
        job_id: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        # rss_enabled는 '바깥 망에서 수집한다'는 뜻으로 함께 쓴다. 시험에서는 꺼 둔다.
        if not listings or not spec.keywords or not self.settings.rss_enabled:
            return []

        articles: list[dict[str, Any]] = []
        for listing in listings:
            try:
                async with self._client(listing) as client:
                    articles += await self._collect_one(client, listing, spec, job_id, start, end)
            except (httpx.HTTPError, ssl.SSLError):
                # 한 곳이 응답하지 않아도 나머지 수집은 계속한다.
                continue
        return articles

    def _client(self, listing: SiteListing) -> httpx.AsyncClient:
        """지면 하나를 읽을 클라이언트.

        금강방송(kcn.tv)은 예전 방식의 TLS 키를 쓰기 때문에 요즘 기본 설정으로는
        연결조차 되지 않는다. 공개된 기사 지면을 읽는 용도로만 수준을 낮춘다.
        """
        verify: Any = True
        if listing.relaxed_tls:
            context = httpx.create_ssl_context(verify=False)
            context.set_ciphers("DEFAULT@SECLEVEL=1")
            verify = context
        return httpx.AsyncClient(
            headers={"User-Agent": self.settings.user_agent},
            timeout=httpx.Timeout(self.settings.request_timeout_seconds),
            follow_redirects=True,
            verify=verify,
        )

    async def _collect_one(
        self,
        client: httpx.AsyncClient,
        listing: SiteListing,
        spec: SearchSpec,
        job_id: str,
        start: datetime,
        end: datetime,
    ) -> list[dict[str, Any]]:
        response = await client.get(listing.list_url)
        response.raise_for_status()
        urls = listing_article_urls(decode_html(response), listing, str(response.url))

        limit = asyncio.Semaphore(4)

        async def one(url: str) -> dict[str, Any] | None:
            async with limit:
                return await self._build(client, url, spec, job_id, start, end)

        built = await asyncio.gather(
            *(one(url) for url in urls[:LISTING_ARTICLE_LIMIT]), return_exceptions=True
        )
        return [item for item in built if isinstance(item, dict)]

    async def _build(
        self,
        client: httpx.AsyncClient,
        url: str,
        spec: SearchSpec,
        job_id: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any] | None:
        try:
            response = await client.get(url)
            if not response.is_success:
                return None
            html = decode_html(response)
        except httpx.HTTPError:
            return None

        resolved_url = str(response.url)
        if not spec.matches_site(resolved_url) or is_excluded_url(resolved_url):
            return None

        metadata = await asyncio.to_thread(
            page_metadata, html, resolved_url, self.settings.timezone
        )
        published_at = metadata["published_at"]
        if not published_at or not is_article_title(metadata["title"], metadata["publisher"]):
            return None
        if not (start <= published_at < end):
            return None

        content = await asyncio.to_thread(extract_article_text, html)
        content = re.sub(r"\n{3,}", "\n\n", strip_ad_lines(content)).strip()
        matched = match_keywords(spec, f"{metadata['title']} {content[:4000]}")
        if matched is None:
            return None

        # 화면에 실을 주소로 저장한다(군산미래신문은 일반 포트로 열리는 모바일 주소).
        public_url = public_article_url(resolved_url)
        article_id = hashlib.sha256(f"{job_id}|{public_url}".encode("utf-8")).hexdigest()[:32]
        signature = normalize_text(f"{metadata['title']} {content[:1200]}")
        return {
            "id": article_id,
            "job_id": job_id,
            "report_date": end.date().isoformat(),
            "title": metadata["title"],
            "publisher": metadata["publisher"],
            "source_url": public_url,
            "published_at": published_at.isoformat(),
            "scraped_at": datetime.now(UTC).isoformat(),
            "summary": content[:280],
            "content": content or metadata["title"],
            "content_hash": hashlib.sha256(signature.encode("utf-8")).hexdigest(),
            "matched_keywords": matched,
            "preferred": 1 if spec.is_preferred(resolved_url) else 0,
            "manual": 0,
            "duplicate_of": None,
            "images": [],
        }


class DuplicateDetector:
    """명백한 재전송 기사를 우선적으로 묶는 보수적인 중복 판정기."""

    @staticmethod
    def _is_duplicate(candidate: dict[str, Any], canonical: dict[str, Any]) -> bool:
        if candidate["content_hash"] == canonical["content_hash"]:
            return True

        title_score = fuzz.ratio(normalize_text(candidate["title"]), normalize_text(canonical["title"]))
        if title_score >= 94:
            return True

        left = normalize_text(candidate["content"])[:1800]
        right = normalize_text(canonical["content"])[:1800]
        if len(left) >= 240 and len(right) >= 240 and fuzz.ratio(left, right) >= 91:
            return True
        return False

    def mark(self, database: Database, job_id: str) -> tuple[int, int]:
        articles = database.articles(job_id, unique_only=False)
        # 같은 보도자료가 여러 곳에 실렸다면 지역 매체 판본을 먼저, 그다음 사진과
        # 본문이 가장 많이 남은 판본을 대표로 남긴다.
        ranked = sorted(
            articles,
            key=lambda article: (
                bool(article.get("manual")),
                bool(article.get("preferred")),
                len(article.get("images") or []),
                len(article["content"]),
            ),
            reverse=True,
        )
        canonical_articles: list[dict[str, Any]] = []
        for article in ranked:
            # 관리자가 손수 넣은 기사는 묶어 숨기지 않는다.
            duplicate_of = (
                None
                if article.get("manual")
                else next(
                    (
                        canonical["id"]
                        for canonical in canonical_articles
                        if self._is_duplicate(article, canonical)
                    ),
                    None,
                )
            )
            database.set_duplicate(article["id"], duplicate_of)
            if duplicate_of is None:
                canonical_articles.append(article)
        return len(articles), len(canonical_articles)
