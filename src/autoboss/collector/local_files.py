"""Local resume file collector supporting PDF, DOCX, TXT, and Markdown files."""

from __future__ import annotations

import hashlib
import io
import logging
import re
from collections.abc import Iterable
from pathlib import Path

from docx import Document
from pypdf import PdfReader

from autoboss.models import CandidateRecord
from autoboss.screener.pii import mask_name

logger = logging.getLogger(__name__)

SUPPORTED_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".docx", ".txt", ".md"})

# Canonical tech keywords matched against resume text (order preserved in output).
DEFAULT_TECH_KEYWORDS: tuple[str, ...] = (
    "Python",
    "TypeScript",
    "JavaScript",
    "AI Agent",
    "LLM",
    "Agent",
    "MCP",
    "RAG",
    "LangGraph",
    "LangChain",
    "FastAPI",
    "Django",
    "Flask",
    "Docker",
    "Kubernetes",
    "K8s",
    "PyTorch",
    "TensorFlow",
    "vLLM",
    "React",
    "Vue",
    "Node.js",
    "Go",
    "Java",
    "C++",
    "Rust",
    "SQL",
    "PostgreSQL",
    "MySQL",
    "Redis",
    "Kafka",
    "Elasticsearch",
    "Milvus",
    "Qdrant",
    "Playwright",
    "Function Calling",
    "Prompt Engineering",
    "OpenAI",
    "Transformers",
    "CUDA",
    "Linux",
    "Git",
    "AWS",
    "GCP",
)

# Ordered from highest to lowest degree so multi-degree resumes keep the highest level.
_EDUCATION_LEVELS: tuple[str, ...] = (
    "博士",
    "硕士",
    "研究生",
    "本科",
    "大专",
    "高中",
)

_FILENAME_NOISE_TOKENS: frozenset[str] = frozenset(
    {
        "简历",
        "个人简历",
        "求职简历",
        "中文简历",
        "英文简历",
        "附件简历",
        "求职",
        "应聘",
        "resume",
        "cv",
        "curriculum",
        "vitae",
        "candidate",
        "profile",
    }
)

_COMMON_CITIES: tuple[str, ...] = (
    "上海",
    "北京",
    "深圳",
    "杭州",
    "广州",
    "成都",
    "苏州",
    "南京",
    "武汉",
    "西安",
    "厦门",
    "重庆",
    "天津",
    "长沙",
    "合肥",
)

_NAME_LABEL_RE = re.compile(r"姓名\s*[:：]\s*([^\s,，|/\\;；()（）\[\]【】]+)")
_FILENAME_SPLIT_RE = re.compile(r"[-_—–\s|｜()（）【】\[\]]+")
_CJK_NAME_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}$")

_SALARY_RANGE_RE = re.compile(
    r"(?:(?:期望|目标)?(?:薪资|月薪)\s*[:：]?\s*)?"
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*[kK]?\s*[-~～至—–]\s*(\d+(?:\.\d+)?)\s*[kK]"
    r"(?:\s*[·•*xX]\s*\d+薪)?(?![A-Za-z0-9])"
)
_SALARY_LABELED_SINGLE_RE = re.compile(
    r"(?:期望|目标)?(?:薪资|月薪)\s*[:：]?\s*(\d+(?:\.\d+)?)\s*[kK]"
    r"(?:\s*[·•*xX]\s*\d+薪)?(?![A-Za-z0-9])"
)
_SALARY_STANDALONE_SINGLE_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*[kK](?![A-Za-z0-9])"
    r"(?!\s*(?:token|tokens|上下文|窗口|视频|分辨率|屏|画质|超清|像素))"
)
_SALARY_NEGOTIABLE_RE = re.compile(r"(?:(?:期望|目标)?(?:薪资|月薪)\s*[:：]?\s*)?面议")

_YEARS_LABELED_RE = re.compile(
    r"(?:工作经验|工作年限|从业年限|研发经验|开发经验|经验)\s*[:：]?\s*"
    r"(\d+(?:\.\d+)?)\s*(?:[-~～至]\s*(\d+(?:\.\d+)?))?\s*年(?:以上|左右|\+)?"
)
_YEARS_INLINE_RE = re.compile(
    r"(?<![0-9近前])(\d+(?:\.\d+)?)\s*(?:[-~～至]\s*(\d+(?:\.\d+)?))?\s*年"
    r"(?:以上|左右|\+)?(?:工作|研发|开发|工程|相关|技术)?(?:经验|年限)?"
)

_AGE_LABELED_RE = re.compile(r"年龄\s*[:：]?\s*(\d{2})\s*岁?")
_AGE_SUFFIX_RE = re.compile(r"(?<!\d)(\d{2})\s*岁")

_CITY_LABELED_RE = re.compile(
    r"(?:期望城市|所在城市|现居地|意向城市|城市|地点)\s*[:：]?\s*([^\s,，|/\\;；]+)"
)


def compute_local_expect_id(content_bytes: bytes) -> str:
    """Compute deterministic expect_id from raw file bytes."""
    digest = hashlib.sha256(content_bytes).hexdigest()[:16]
    return f"local_{digest}"


def _extract_text_from_pdf(content_bytes: bytes) -> str:
    """Extract text from PDF bytes using pypdf.PdfReader."""
    reader = PdfReader(io.BytesIO(content_bytes))
    pages_text: list[str] = []
    for page in reader.pages:
        page_text = page.extract_text() or ""
        if page_text.strip():
            pages_text.append(page_text.strip())
    return "\n\n".join(pages_text).strip()


def _extract_text_from_docx(content_bytes: bytes) -> str:
    """Extract text from DOCX bytes (paragraphs and tables) using python-docx."""
    doc = Document(io.BytesIO(content_bytes))
    chunks: list[str] = []

    for paragraph in doc.paragraphs:
        text = paragraph.text.strip()
        if text:
            chunks.append(text)

    for table in doc.tables:
        for row in table.rows:
            row_cells: list[str] = []
            for cell in row.cells:
                cell_text = " ".join(
                    part.strip() for part in cell.text.splitlines() if part.strip()
                )
                if cell_text and (not row_cells or row_cells[-1] != cell_text):
                    row_cells.append(cell_text)
            if row_cells:
                chunks.append(" | ".join(row_cells))

    return "\n".join(chunks).strip()


def _extract_text_from_plain(content_bytes: bytes) -> str:
    """Decode UTF-8 (with optional BOM) or GB18030 text for .txt/.md files."""
    try:
        return content_bytes.decode("utf-8-sig").strip()
    except UnicodeDecodeError:
        return content_bytes.decode("gb18030").strip()


def extract_resume_text(file_path: Path, content_bytes: bytes) -> str:
    """Extract plain text from a supported local resume file."""
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        return _extract_text_from_pdf(content_bytes)
    if suffix == ".docx":
        return _extract_text_from_docx(content_bytes)
    if suffix in {".txt", ".md"}:
        return _extract_text_from_plain(content_bytes)
    raise ValueError(f"Unsupported resume file extension: {suffix}")


def extract_name(text: str, file_path: Path) -> str:
    """Extract candidate name from explicit text labels or filename stem."""
    match = _NAME_LABEL_RE.search(text)
    if match:
        candidate_name = match.group(1).strip("：:，,。.;；")
        if candidate_name:
            return candidate_name

    stem = file_path.stem.strip()
    if not stem:
        return ""

    tokens = [tok.strip() for tok in _FILENAME_SPLIT_RE.split(stem) if tok.strip()]
    cleaned_tokens = [
        tok
        for tok in tokens
        if tok.lower() not in _FILENAME_NOISE_TOKENS and not tok.isdigit()
    ]

    for token in cleaned_tokens:
        if _CJK_NAME_RE.match(token):
            return token

    if cleaned_tokens:
        return cleaned_tokens[0]
    return stem


def extract_salary(text: str) -> tuple[str, float | None, float | None]:
    """Extract salary text and numeric min/max bounds (in K/month)."""
    range_match = _SALARY_RANGE_RE.search(text)
    if range_match:
        low = float(range_match.group(1))
        high = float(range_match.group(2))
        if low > high:
            low, high = high, low
        if 1.0 <= low <= 300.0 and 1.0 <= high <= 500.0:
            return f"{low:g}-{high:g}K", low, high

    labeled_single = _SALARY_LABELED_SINGLE_RE.search(text)
    if labeled_single:
        val = float(labeled_single.group(1))
        if 1.0 <= val <= 300.0:
            return f"{val:g}K", val, val

    for single_match in _SALARY_STANDALONE_SINGLE_RE.finditer(text):
        val = float(single_match.group(1))
        if 5.0 <= val <= 200.0:
            return f"{val:g}K", val, val

    if _SALARY_NEGOTIABLE_RE.search(text):
        return "面议", None, None

    return "", None, None


def _parse_years_match(match: re.Match[str]) -> float | None:
    low = float(match.group(1))
    high_raw = match.group(2)
    if high_raw is not None:
        high = float(high_raw)
        if low > high:
            low, high = high, low
        if 0.0 < low <= 45.0 and 0.0 < high <= 45.0:
            return round((low + high) / 2.0, 1)
        return None
    if 0.0 < low <= 45.0:
        return low
    return None


def extract_years_experience(text: str) -> float | None:
    """Extract years of experience from resume text (e.g. '5年', '3-5年')."""
    labeled = _YEARS_LABELED_RE.search(text)
    if labeled:
        parsed = _parse_years_match(labeled)
        if parsed is not None:
            return parsed

    for match in _YEARS_INLINE_RE.finditer(text):
        parsed = _parse_years_match(match)
        if parsed is not None:
            return parsed

    return None


def extract_education(text: str) -> str:
    """Extract highest recognized Chinese education degree from resume text."""
    for degree in _EDUCATION_LEVELS:
        if degree in text:
            return degree
    return ""


def extract_age(text: str) -> int | None:
    """Extract candidate age (18-65) from resume text."""
    for pattern in (_AGE_LABELED_RE, _AGE_SUFFIX_RE):
        for match in pattern.finditer(text):
            age = int(match.group(1))
            if 18 <= age <= 65:
                return age
    return None


def extract_city(text: str) -> str:
    """Extract city from explicit city labels when present."""
    match = _CITY_LABELED_RE.search(text)
    if not match:
        return ""
    value = match.group(1)
    for city in _COMMON_CITIES:
        if city in value:
            return city
    return value[:10]


def _keyword_in_text(keyword: str, text: str) -> bool:
    """Case-insensitive keyword matching with ASCII word boundaries where appropriate."""
    kw = keyword.strip()
    if not kw:
        return False
    # If keyword is pure ASCII alphanumeric/symbols, apply boundary guards to avoid partial hits
    # such as matching "Go" inside "Google" or "RAG" inside "storage".
    if kw.isascii():
        escaped = re.escape(kw)
        prefix = r"(?<![A-Za-z0-9_])" if kw[0].isalnum() else ""
        suffix = r"(?![A-Za-z0-9_+#])" if kw[-1].isalnum() else ""
        return re.search(f"{prefix}{escaped}{suffix}", text, re.IGNORECASE) is not None
    return kw.lower() in text.lower()


def extract_skills(
    text: str,
    extra_keywords: Iterable[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Extract recognized tech skills and matched search keywords from resume text.

    Returns:
        (skills, matched_extra_keywords)
    """
    skills: list[str] = []
    seen_lower: set[str] = set()

    for kw in DEFAULT_TECH_KEYWORDS:
        if _keyword_in_text(kw, text):
            lowered = kw.lower()
            if lowered not in seen_lower:
                seen_lower.add(lowered)
                skills.append(kw)

    matched_extra: list[str] = []
    if extra_keywords:
        for raw_kw in extra_keywords:
            kw = raw_kw.strip()
            if not kw:
                continue
            if _keyword_in_text(kw, text):
                matched_extra.append(kw)
                lowered = kw.lower()
                if lowered not in seen_lower:
                    seen_lower.add(lowered)
                    skills.append(kw)

    return skills, matched_extra


class LocalResumeCollector:
    """Import local resume files (.pdf, .docx, .txt, .md) into CandidateRecord objects."""

    def __init__(self, *, summary_max_chars: int = 1500) -> None:
        self.summary_max_chars = summary_max_chars

    def collect_file(
        self,
        file_path: Path,
        job_id: str,
        *,
        keywords: list[str] | None = None,
    ) -> CandidateRecord | None:
        """Parse a single local resume file into a CandidateRecord.

        Returns ``None`` if the file is unreadable, corrupt, or contains no text.
        """
        path = Path(file_path)
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            logger.debug("Skipping unsupported file extension: %s", path)
            return None

        try:
            content_bytes = path.read_bytes()
        except OSError as exc:
            logger.warning("Failed to read local resume file %s: %s", path, exc)
            return None

        if not content_bytes:
            logger.warning("Skipping empty local resume file: %s", path)
            return None

        try:
            full_text = extract_resume_text(path, content_bytes)
        except Exception as exc:
            logger.warning("Failed to parse local resume file %s: %s", path, exc)
            return None

        if not full_text or not full_text.strip():
            logger.warning("Skipping local resume file with no extractable text: %s", path)
            return None

        expect_id = compute_local_expect_id(content_bytes)
        name = extract_name(full_text, path)
        name_masked = mask_name(name, expect_id)
        salary_text, salary_k_min, salary_k_max = extract_salary(full_text)
        years_experience = extract_years_experience(full_text)
        education = extract_education(full_text)
        age = extract_age(full_text)
        city = extract_city(full_text)
        skills, matched_keywords = extract_skills(full_text, extra_keywords=keywords)

        return CandidateRecord(
            expect_id=expect_id,
            job_id=job_id,
            source="local_file",
            name=name,
            name_masked=name_masked,
            age=age,
            years_experience=years_experience,
            education=education,
            city=city,
            salary_text=salary_text,
            salary_k_min=salary_k_min,
            salary_k_max=salary_k_max,
            active_status="本地简历",
            keyword_matched=", ".join(matched_keywords),
            skills=skills,
            summary_text=full_text[: self.summary_max_chars],
            detail_text=full_text,
            raw_summary={
                "file_path": str(path),
                "file_name": path.name,
                "file_ext": path.suffix.lower(),
                "file_size_bytes": len(content_bytes),
            },
        )

    def collect_from_dir(
        self,
        directory: Path,
        job_id: str,
        *,
        keywords: list[str] | None = None,
        recursive: bool = True,
    ) -> list[CandidateRecord]:
        """Scan a directory for local resumes and parse them into CandidateRecord items.

        Gracefully skips unreadable or corrupt files while logging warnings.
        """
        root = Path(directory)
        if not root.exists():
            raise FileNotFoundError(f"Resume directory not found: {root}")
        if not root.is_dir():
            raise NotADirectoryError(f"Path is not a directory: {root}")

        iterator = root.rglob("*") if recursive else root.glob("*")
        candidate_files = sorted(
            (
                p
                for p in iterator
                if p.is_file()
                and p.suffix.lower() in SUPPORTED_EXTENSIONS
                and not p.name.startswith("~$")
            ),
            key=lambda p: p.as_posix(),
        )

        records: list[CandidateRecord] = []
        for file_path in candidate_files:
            record = self.collect_file(file_path, job_id, keywords=keywords)
            if record is not None:
                records.append(record)

        return records
