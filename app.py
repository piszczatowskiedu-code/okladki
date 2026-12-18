"""
EAN Image Manager — Streamlit Application
Pobiera grafiki na podstawie EAN-ów przez Power Automate webhook,
analizuje je i eksportuje do OneDrive.
"""

import io
import json
import re
import logging
from dataclasses import dataclass, field
from html import escape as html_escape
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from config import (
    WEBHOOK_URL_FETCH,
    WEBHOOK_URL_ONEDRIVE,
    BATCH_SIZE,
    PAGE_TITLE,
)

from ean_processor import fetch_ean_urls_batch
from image_analyzer import analyze_images_parallel
from onedrive_exporter import export_to_onedrive

from image_optimizer import (
    OptimizationConfig,
    OptimizationSummary,
    optimize_dataframe,
    upscale_to_min_side,
    PRESETS,
)


# ── Constants ──────────────────────────────────────────────────────────────
MAX_EANS = 500
CARDS_PER_ROW = 6
ITEMS_PER_PAGE = 48  # 8 pełnych rzędów po 6 kart
TEXTAREA_HEIGHT = 180

# Auto-reject: minimalna długość KRÓTSZEGO boku okładki (px)
MIN_SIDE_OPTIONS = [300, 400, 500]
DEFAULT_MIN_SIDE = 500
# Ile px brakującego krótszego boku wolno „dociągnąć” powiększeniem w locie
UPSCALE_TOLERANCE_PX = 50
CSS_FILE = Path(__file__).parent / "styles" / "main.css"

# Column name mapping (internal english ↔ display polish)
COL_STATUS = "status"
COL_URL = "url"
COL_EAN = "ean"
COL_NAME = "name"
COL_RESOLUTION = "resolution"
COL_FILE_SIZE = "file_size"
COL_EXTENSION = "extension"
COL_ERROR = "error"

# Before-optimization column names
COL_RESOLUTION_BEFORE = "_resolution_before"
COL_FILE_SIZE_BEFORE = "_file_size_before"
COL_EXTENSION_BEFORE = "_extension_before"

DISPLAY_LABELS = {
    COL_NAME: "Nazwa produktu",
    COL_RESOLUTION: "Rozdzielczość",
    COL_FILE_SIZE: "Rozmiar",
    COL_EXTENSION: "Rozszerzenie",
    COL_ERROR: "Błąd",
    COL_STATUS: "Status",
    COL_EAN: "EAN",
    COL_URL: "URL",
}

# Legacy column remapping – if analyze_images_parallel returns Polish names
_LEGACY_COLUMN_MAP = {
    "rozdzielczość": COL_RESOLUTION,
    "rozmiar": COL_FILE_SIZE,
    "rozszerzenie": COL_EXTENSION,
    "błąd": COL_ERROR,
    "nazwa": COL_NAME,
}

# User-friendly error messages
_USER_ERRORS: dict[type, str] = {
    ConnectionError: "Nie można połączyć się z serwerem. Sprawdź połączenie sieciowe.",
    TimeoutError: "Serwer nie odpowiedział w wyznaczonym czasie. Spróbuj ponownie.",
    OSError: "Problem z połączeniem sieciowym. Sprawdź konfigurację.",
}

# ── Logging ────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
logger = logging.getLogger(__name__)


# ── State management ──────────────────────────────────────────────────────
@dataclass
class AppState:
    """Centralny stan aplikacji — eliminuje magiczne klucze w session_state."""

    results_df: Optional[pd.DataFrame] = None
    rejected_eans: set[str] = field(default_factory=set)
    export_done: bool = False
    last_eans: str = ""
    last_valid_eans: set[str] = field(default_factory=set)
    strict_ean: bool = False
    min_side_px: int = DEFAULT_MIN_SIDE
    upscale_near_min: bool = True
    # Cache: pozwala nie pytać ponownie webhooka, gdy zmieniły się tylko ustawienia
    last_url_map: dict = field(default_factory=dict)
    last_settings_sig: str = ""
    # ── Optymalizacja grafik ──
    optimization_config: OptimizationConfig = field(
        default_factory=lambda: PRESETS["E-commerce"]
    )
    optimization_summary: Optional[OptimizationSummary] = None
    optimized: bool = False


def get_state() -> AppState:
    if "_app_state" not in st.session_state:
        st.session_state._app_state = AppState()
    return st.session_state._app_state


# ── Validation helpers ────────────────────────────────────────────────────
def validate_ean(code: str, strict: bool = False) -> bool:
    if not re.fullmatch(r"\d{8}|\d{13}|\d{14}", code):
        return False
    if not strict:
        return True
    digits = [int(d) for d in code]
    checksum = sum(
        d * (3 if i % 2 == len(digits) % 2 else 1)
        for i, d in enumerate(digits[:-1])
    )
    return (10 - checksum % 10) % 10 == digits[-1]


def parse_eans(raw: str, strict: bool = False) -> tuple[list[str], list[str]]:
    seen: set[str] = set()
    valid: list[str] = []
    invalid: list[str] = []
    for line in raw.strip().splitlines():
        ean = line.strip()
        if not ean or ean in seen:
            continue
        seen.add(ean)
        if validate_ean(ean, strict=strict):
            valid.append(ean)
        else:
            invalid.append(ean)
    return valid, invalid


def sanitize_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return ""
    return html_escape(url, quote=True)


def user_error_message(exc: Exception) -> str:
    for exc_type, msg in _USER_ERRORS.items():
        if isinstance(exc, exc_type):
            return msg
    return "Wystąpił nieoczekiwany błąd. Sprawdź logi lub spróbuj ponownie."


def normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns=_LEGACY_COLUMN_MAP)


# ── Statistics ─────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class AnalysisStats:
    total: int
    ok: int
    errors: int
    missing: int
    rejected: int   # OK, ale odrzucone (za małe / ręcznie)
    accepted: int   # OK i NIEodrzucone — to faktycznie trafi do eksportu
    optimized: int  # spośród zaakceptowanych
    upscaled: int   # spośród zaakceptowanych


def compute_stats(df: pd.DataFrame, rejected_eans: set[str]) -> AnalysisStats:
    total = len(df)
    ok_mask = df[COL_STATUS] == "OK"
    ok = int(ok_mask.sum())
    missing = int((df[COL_STATUS] == "brak obrazu").sum())
    errors = total - ok - missing

    rejected_mask = ok_mask & df[COL_EAN].astype(str).isin(rejected_eans)
    accepted_mask = ok_mask & ~rejected_mask

    def _count(col: str) -> int:
        if col not in df.columns:
            return 0
        return int((accepted_mask & df[col].fillna(False).astype(bool)).sum())

    return AnalysisStats(
        total=total,
        ok=ok,
        errors=errors,
        missing=missing,
        rejected=int(rejected_mask.sum()),
        accepted=int(accepted_mask.sum()),
        optimized=_count("_was_optimized"),
        upscaled=_count("_was_upscaled"),
    )


def render_stats_html(s: AnalysisStats) -> str:
    def make_box(icon: str, label: str, value: str, extra_class: str = "") -> str:
        return (
            '<div class="stat-box {extra_class}">'.format(extra_class=extra_class)
            + '<div class="stat-box-row">'
            + f'<div class="stat-icon">{icon}</div>'
            + '<div class="stat-box-content">'
            + f'<div class="stat-label">{label}</div>'
            + f'<div class="stat-value {extra_class}">{value}</div>'
            + '</div>'
            + '</div>'
            + '</div>'
        )

    upscaled_box = ""
    if s.upscaled > 0:
        upscaled_box = make_box('🔍', 'Powiększone', str(s.upscaled), 'blue')

    optimized_box = ""
    if s.optimized > 0:
        optimized_box = make_box('⚡', 'Zoptymalizowane', str(s.optimized), 'purple')

    boxes = (
        make_box('📊', 'Łącznie', str(s.total), 'blue')
        + make_box('✅', 'OK', str(s.ok), 'green')
        + make_box('📭', 'Brak grafiki', str(s.missing), 'orange')
        + make_box('❌', 'Błędy', str(s.errors), 'red')
        + make_box('🗑', 'Odrzucone', str(s.rejected), 'orange')
        + make_box('✓', 'Zaakceptowane', str(s.accepted), 'default')
        + upscaled_box
        + optimized_box
    )

    return '<div class="stat-row">' + boxes + "</div>"


# ── Product card renderer ─────────────────────────────────────────────────
def render_product_card_html(row: pd.Series, is_rejected: bool) -> str:
    """Generate safe HTML for a single product card, showing before/after optimization."""
    status = str(row.get(COL_STATUS, ""))
    url = sanitize_url(str(row.get(COL_URL, "") or ""))
    ean = html_escape(str(row.get(COL_EAN, "")))
    name = html_escape(str(row.get(COL_NAME, "") or ""))
    err = html_escape(str(row.get(COL_ERROR, "") or ""))

    # Current (after optimization) values
    resolution = html_escape(str(row.get(COL_RESOLUTION, "") or ""))
    file_size = html_escape(str(row.get(COL_FILE_SIZE, "") or ""))
    extension = html_escape(str(row.get(COL_EXTENSION, "") or ""))

    # Before optimization values
    resolution_before = html_escape(str(row.get(COL_RESOLUTION_BEFORE, "") or ""))
    file_size_before = html_escape(str(row.get(COL_FILE_SIZE_BEFORE, "") or ""))
    extension_before = html_escape(str(row.get(COL_EXTENSION_BEFORE, "") or ""))

    was_optimized = bool(row.get("_was_optimized", False))
    was_upscaled = bool(row.get("_was_upscaled", False))

    # Status badge
    if status == "OK":
        status_class = "status-ok"
        badge = "<span class='badge badge-ok'>✓ OK</span>"
    elif status == "brak obrazu":
        status_class = "status-warn"
        badge = "<span class='badge badge-warn'>⚠ BRAK</span>"
    else:
        status_class = "status-error"
        badge = "<span class='badge badge-err'>✗ BŁĄD</span>"

    rejected_class = "rejected" if is_rejected else ""

    # Optimized badge
    opt_badge = (
        "<span class='badge badge-opt' title='Zoptymalizowano'>⚡</span>"
        if was_optimized else ""
    )
    up_badge = (
        "<span class='badge badge-opt' title='Powiększono do minimum'>🔍</span>"
        if was_upscaled else ""
    )

    # Image area
    if status == "OK" and url:
        image_html = (
            f"<a href='{url}' target='_blank' rel='noopener noreferrer' style='display:block;cursor:zoom-in;'>"
            f"<img src='{url}' class='card-image' alt='EAN {ean}' "
            f"loading='lazy' onerror=\"this.parentElement.style.display='none'\">"
            f"</a>"
        )
    elif status == "brak obrazu":
        image_html = (
            "<div class='card-placeholder warn'>"
            "<span class='card-placeholder-icon'>📭</span>"
            "<span class='card-placeholder-text'>Brak grafiki</span>"
            "</div>"
        )
    else:
        image_html = (
            "<div class='card-placeholder error'>"
            "<span class='card-placeholder-icon'>❌</span>"
            "<span class='card-placeholder-text'>Błąd pobierania</span>"
            "</div>"
        )

    # Meta: bieżące wartości (po optymalizacji) w jednym wierszu
    meta_parts: list[str] = []
    if resolution:
        meta_parts.append(f"<span class='card-meta-item'>📐 {resolution}</span>")
    if file_size:
        meta_parts.append(f"<span class='card-meta-item'>💾 {file_size}</span>")
    if extension:
        meta_parts.append(f"<span class='card-meta-item'>🗂 {extension}</span>")
    meta_html = (
        f"<div class='card-meta'>{''.join(meta_parts)}</div>" if meta_parts else ""
    )

    # Dodatkowy wiersz „było: …” tylko dla zmienionych grafik
    before_html = ""
    if was_optimized or was_upscaled:
        before_html = _render_before_row(
            resolution_before, file_size_before, extension_before,
            resolution, file_size, extension,
        )

    # Error line
    error_html = ""
    if err and status != "brak obrazu":
        short_err = (err[:40] + "...") if len(err) > 40 else err
        error_html = f"<div class='card-error'>⚠️ {short_err}</div>"

    name_html = (
        f"<div class='card-name' title='{name}'>{name}</div>" if name else ""
    )

    return (
        f"<div class='product-card {status_class} {rejected_class}'>"
        f"  <div class='card-media'>{image_html}</div>"
        f"  <div class='card-body'>"
        f"    <div class='card-header'>"
        f"      <span class='card-ean'>{ean}</span>"
        f"      <div class='card-badges'>{badge}{up_badge}{opt_badge}</div>"
        f"    </div>"
        f"    {name_html}"
        f"    {meta_html}"
        f"    {before_html}"
        f"    {error_html}"
        f"  </div>"
        f"</div>"
    )


def _render_before_row(
    res_before: str, size_before: str, ext_before: str,
    res_after: str, size_after: str, ext_after: str,
) -> str:
    """Jeden kompaktowy wiersz „było: 485×745 · 62.8 KB” — tylko pola, które się zmieniły."""
    changed: list[str] = []
    if res_before and res_after and res_before != res_after:
        changed.append(res_before)
    if size_before and size_after and size_before != size_after:
        changed.append(size_before)
    if ext_before and ext_after and ext_before != ext_after:
        same_family = {ext_before.upper(), ext_after.upper()} <= {"JPG", "JPEG"}
        if not same_family:
            changed.append(f"{ext_before}→{ext_after}")
    if not changed:
        return ""
    return (
        "<div class='card-meta-before' title='Wartości oryginału'>"
        f"<b>było</b>{' · '.join(changed)}</div>"
    )


# ── CSS loader ─────────────────────────────────────────────────────────────
# Nakładka na styles/main.css: kafelki o STAŁEJ wysokości, kompaktowe pod 6 kolumn.
CARD_LAYOUT_CSS = """
.product-card{display:flex;flex-direction:column;height:344px;overflow:hidden;box-sizing:border-box}
.product-card .card-media{flex:0 0 210px;height:210px;display:flex;align-items:center;justify-content:center;overflow:hidden;background:rgba(0,0,0,.22)}
.product-card .card-media>a{display:flex!important;align-items:center;justify-content:center;width:100%;height:100%}
.product-card .card-media .card-image{width:auto!important;height:auto!important;max-width:100%!important;max-height:100%!important;object-fit:contain!important;aspect-ratio:auto!important}
.product-card .card-media .card-placeholder{width:100%;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center}
.product-card .card-body{flex:1 1 auto;min-height:0;padding:.55rem .7rem .6rem!important;display:flex;flex-direction:column;gap:.3rem;overflow:hidden}
.product-card .card-header{display:flex;align-items:center;justify-content:space-between;gap:.35rem;flex-wrap:nowrap;margin:0!important}
.product-card .card-ean{font-size:.78rem!important;white-space:nowrap}
.product-card .card-badges{display:flex;gap:.25rem;flex:none}
.product-card .badge{font-size:.6rem!important;padding:.1rem .35rem!important;white-space:nowrap}
.product-card .card-name{font-size:.74rem!important;line-height:1.3!important;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:2.6em;margin:0!important}
.product-card .card-meta{display:flex;flex-wrap:wrap;gap:.15rem .6rem;margin:0!important}
.product-card .card-meta-item{white-space:nowrap;font-size:.68rem!important}
.product-card .card-meta-before{font-size:.66rem;line-height:1.2;color:var(--text-muted,#8b8fa3);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.product-card .card-meta-before b{font-weight:600;text-transform:uppercase;letter-spacing:.04em;margin-right:.35rem;color:#a78bfa;font-size:.6rem}
.product-card .card-error{font-size:.66rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
"""


def load_css() -> None:
    if CSS_FILE.is_file():
        st.markdown(
            f"<style>{CSS_FILE.read_text(encoding='utf-8')}</style>",
            unsafe_allow_html=True,
        )
    else:
        logger.warning("CSS file not found at %s", CSS_FILE)
    # Nakładka kart po main.css, żeby miała pierwszeństwo
    st.markdown(f"<style>{CARD_LAYOUT_CSS}</style>", unsafe_allow_html=True)


# ── Optimization config panel ─────────────────────────────────────────────

def render_optimization_config_panel(state: AppState) -> OptimizationConfig:
    """
    Renders the optimization configuration panel at the top of the page.
    Returns the current OptimizationConfig built from UI selections.
    """
    config = PRESETS["E-commerce"]

    if config.enabled:
        with st.expander(
            f"Ustawienia optymalizacji: "
            f"max {config.max_width}×{config.max_height} px - "
            f"{config.max_file_size_kb} KB - "
            f"JPEG {config.jpeg_quality}% - "
            f"WebP {config.webp_quality}%",
            expanded=False,
        ):
            col1, col2 = st.columns(2)

            with col1:
                st.markdown("##### 📐 Rozdzielczość")
                max_w = st.number_input(
                    "Max szerokość (px)", min_value=200, max_value=10000,
                    value=config.max_width, step=100, key="opt_max_w",
                )
                max_h = st.number_input(
                    "Max wysokość (px)", min_value=200, max_value=10000,
                    value=config.max_height, step=100, key="opt_max_h",
                )

            with col1:
                st.markdown("##### 🎨 Jakość kompresji")
                jpeg_q = st.slider(
                    "JPEG quality", min_value=30, max_value=100,
                    value=config.jpeg_quality, key="opt_jpeg_q",
                )
                webp_q = st.slider(
                    "WebP quality", min_value=30, max_value=100,
                    value=config.webp_quality, key="opt_webp_q",
                )
                max_size = st.number_input(
                    "Max rozmiar pliku (KB)", min_value=100, max_value=20000,
                    value=config.max_file_size_kb, step=100, key="opt_max_size",
                )

            with col2:
                st.markdown("##### 🔧 Opcje")
                convert_bmp = st.checkbox("BMP → JPEG", value=config.convert_bmp_to_jpeg, key="opt_bmp")
                convert_tiff = st.checkbox("TIFF → JPEG", value=config.convert_tiff_to_jpeg, key="opt_tiff")
                convert_webp = st.checkbox("WebP → PNG", value=config.convert_webp_to_png, key="opt_webp")
                convert_png = st.checkbox("PNG → JPEG (bez alpha)", value=config.convert_png_to_jpeg_if_no_alpha, key="opt_png")
                strip_meta = st.checkbox("Usuń metadane EXIF", value=config.strip_metadata, key="opt_strip")
                sharpen = st.checkbox("Wyostrz po skalowaniu", value=config.sharpen_after_resize, key="opt_sharpen")
                progressive = st.checkbox("Progresywny JPEG", value=config.progressive_jpeg, key="opt_progressive")

            config = OptimizationConfig(
                enabled=True,
                max_width=max_w,
                max_height=max_h,
                max_file_size_kb=max_size,
                jpeg_quality=jpeg_q,
                webp_quality=webp_q,
                convert_bmp_to_jpeg=convert_bmp,
                convert_tiff_to_jpeg=convert_tiff,
                convert_webp_to_png=convert_webp,
                convert_png_to_jpeg_if_no_alpha=convert_png,
                strip_metadata=strip_meta,
                sharpen_after_resize=sharpen,
                progressive_jpeg=progressive,
            )

    return config


# ══════════════════════════════════════════════════════════════════════════
#  MAIN APPLICATION
# ══════════════════════════════════════════════════════════════════════════


def main() -> None:
    st.set_page_config(
        page_title=PAGE_TITLE,
        page_icon="🖼️",
        layout="wide",
        initial_sidebar_state="collapsed",
    )

    load_css()
    state = get_state()

    # ── Header ─────────────────────────────────────────────────────────
    st.markdown(
        """
        <div class="app-header">
            <div class="header-content">
                <div class="header-icon">🖼️</div>
                <div class="header-text">
                    <h1>Pobieranie okładek na podstawie EAN</h1>
                </div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # ── Section 1: EAN-y (lewa kolumna) + ustawienia (prawa kolumna) ────
    st.markdown(
        '<div class="section-card">'
        '<div class="section-title">'
        '<span class="step-number">1</span> Wklej kody EAN'
        "</div>",
        unsafe_allow_html=True,
    )

    left_col, right_col = st.columns([3, 2], gap="large")

    # Prawą kolumnę wypełniamy PIERWSZĄ (o położeniu decyduje kolejność
    # utworzenia kolumn, nie kolejność kodu) — dzięki temu podgląd walidacji
    # po lewej widzi aktualny stan checkboxa „ścisła walidacja”.
    with right_col:
        st.markdown("##### ⚙️ Ustawienia")

        opt_config = render_optimization_config_panel(state)
        state.optimization_config = opt_config

        state.min_side_px = st.radio(
            "📏 Odrzucaj okładki, których krótszy bok ma mniej niż:",
            options=MIN_SIDE_OPTIONS,
            index=MIN_SIDE_OPTIONS.index(state.min_side_px)
            if state.min_side_px in MIN_SIDE_OPTIONS
            else MIN_SIDE_OPTIONS.index(DEFAULT_MIN_SIDE),
            format_func=lambda v: f"poniżej {v} px",
            horizontal=True,
            help=(
                "Okładki z krótszym bokiem poniżej wybranego progu są "
                "automatycznie odrzucane po pobraniu (jeszcze przed optymalizacją). "
                "Zmiana progu działa przy kolejnym pobieraniu."
            ),
        )

        state.upscale_near_min = st.checkbox(
            f"🔍 Powiększ okładki, którym brakuje do progu max {UPSCALE_TOLERANCE_PX} px",
            value=state.upscale_near_min,
            help=(
                f"Jeśli krótszy bok mieści się w przedziale "
                f"{state.min_side_px - UPSCALE_TOLERANCE_PX}–{state.min_side_px - 1} px, "
                f"grafika jest powiększana do {state.min_side_px} px "
                "(Lanczos + lekkie wyostrzenie) i akceptowana zamiast odrzucana."
            ),
        )

        state.strict_ean = st.checkbox(
            "🔒 Ścisła walidacja EAN (cyfra kontrolna)",
            value=state.strict_ean,
            help=(
                "Wyłącz, jeśli używasz wewnętrznych kodów bez prawidłowej "
                "cyfry kontrolnej."
            ),
        )

    with left_col:
        ean_input = st.text_area(
            label="Kody EAN (jeden na linię)",
            height=TEXTAREA_HEIGHT,
            placeholder="5901234123457\n5901234123458\n5901234123459\n...",
            label_visibility="collapsed",
            value=state.last_eans,
        )

        col_btn, col_info = st.columns([2, 3], gap="small")
        with col_btn:
            submit = st.button("Wyślij i pobierz", use_container_width=True)
        with col_info:
            if ean_input.strip():
                valid_preview, invalid_preview = parse_eans(
                    ean_input, strict=state.strict_ean
                )
                parts: list[str] = [
                    f"Wykryto **{len(valid_preview)}** poprawnych kodów EAN"
                ]
                if invalid_preview:
                    parts.append(f"⚠️ {len(invalid_preview)} nieprawidłowych")
                parts.append(f"Batch size: {BATCH_SIZE}")
                st.caption(" · ".join(parts))

    st.markdown("</div>", unsafe_allow_html=True)

    # ── Section 2: Processing ─────────────────────────────────────────
    if submit and ean_input.strip():
        valid_eans, invalid_eans = parse_eans(
            ean_input, strict=state.strict_ean
        )

        if invalid_eans:
            preview = ", ".join(invalid_eans[:10])
            suffix = (
                f" … i {len(invalid_eans) - 10} więcej"
                if len(invalid_eans) > 10
                else ""
            )
            st.warning(
                f"⚠️ Pominięto {len(invalid_eans)} nieprawidłowych wpisów: "
                f"{preview}{suffix}"
            )

        if not valid_eans:
            st.error("Nie wykryto żadnych prawidłowych kodów EAN.")
        elif len(valid_eans) > MAX_EANS:
            st.error(
                f"Maksymalna liczba kodów EAN to {MAX_EANS}. "
                f"Podano: {len(valid_eans)}."
            )
        else:
            same_eans = (
                state.results_df is not None
                and set(valid_eans) == state.last_valid_eans
            )
            settings_sig = repr(
                (state.min_side_px, state.upscale_near_min, opt_config)
            )

            if same_eans and settings_sig == state.last_settings_sig:
                st.info(
                    "ℹ️ Już pobrano wyniki dla tych EAN-ów przy tych samych "
                    "ustawieniach. Zmień listę lub ustawienia, aby pobrać ponownie."
                )
            else:
                state.last_eans = ean_input
                state.rejected_eans = set()
                state.export_done = False
                state.optimization_summary = None
                state.optimized = False

                if same_eans and state.last_url_map:
                    # Zmieniły się tylko ustawienia — nie pytamy ponownie Power Automate
                    ean_url_map = state.last_url_map
                else:
                    ean_url_map = _fetch_urls(valid_eans)
                    if ean_url_map is None:
                        st.stop()

                outcome = _analyze_and_optimize(
                    valid_eans,
                    ean_url_map,
                    opt_config,
                    min_side=state.min_side_px,
                    upscale=state.upscale_near_min,
                )
                if outcome is None:
                    st.stop()
                df, summary, rejected = outcome

                state.results_df = df
                state.last_valid_eans = set(valid_eans)
                state.last_url_map = ean_url_map
                state.last_settings_sig = settings_sig
                state.optimization_summary = summary
                state.optimized = summary is not None and summary.optimized > 0
                state.rejected_eans = rejected
                st.rerun()

    elif submit and not ean_input.strip():
        st.warning("⚠️ Wklej przynajmniej jeden kod EAN.")

    # ── Section 3: Results ────────────────────────────────────────────
    _render_results(state)

    # ── Footer ────────────────────────────────────────────────────────
    st.markdown(
        '<div class="app-footer">'
        "<p>EAN Image Manager · Streamlit + Pillow + httpx</p>"
        "</div>",
        unsafe_allow_html=True,
    )


# ── Processing helpers ────────────────────────────────────────────────────


def _parse_resolution(res: object) -> Optional[tuple[int, int]]:
    """„800×600” / „800x600” → (800, 600); None gdy nie da się sparsować."""
    parts = str(res or "").replace("×", "x").lower().split("x")
    if len(parts) != 2:
        return None
    try:
        return int(parts[0].strip()), int(parts[1].strip())
    except ValueError:
        return None


def _format_size(n_bytes: int) -> str:
    kb = n_bytes / 1024
    return f"{kb:.1f} KB" if kb < 1024 else f"{kb / 1024:.2f} MB"


def _classify_by_min_side(
    df: pd.DataFrame, min_side: int, upscale: bool
) -> tuple[set[str], list]:
    """
    Dzieli wiersze OK wg krótszego boku (rozdzielczość ORYGINAŁU — wywoływane
    przed optymalizacją):
      • krótszy bok ≥ min_side                       → bez zmian,
      • upscale i brakuje ≤ UPSCALE_TOLERANCE_PX     → do powiększenia,
      • w pozostałych przypadkach                    → odrzucone.

    Zwraca (rejected_eans, indeksy_do_powiększenia).
    """
    rejected: set[str] = set()
    to_upscale: list = []
    if COL_RESOLUTION not in df.columns or COL_EAN not in df.columns:
        return rejected, to_upscale

    for idx, row in df.iterrows():
        if str(row.get(COL_STATUS, "")) != "OK":
            continue
        dims = _parse_resolution(row.get(COL_RESOLUTION))
        if dims is None:
            continue
        short = min(dims)
        if short >= min_side:
            continue
        if upscale and short >= min_side - UPSCALE_TOLERANCE_PX:
            to_upscale.append(idx)
        else:
            rejected.add(str(row[COL_EAN]))

    return rejected, to_upscale


def _apply_upscale(
    df: pd.DataFrame, indices: list, min_side: int
) -> tuple[int, set[str]]:
    """
    Powiększa wskazane wiersze do `min_side` (Lanczos + lekkie wyostrzenie) i
    aktualizuje bajty oraz metadane. Zwraca (liczba_powiększonych, EAN-y_z_błędem).
    """
    done = 0
    failed: set[str] = set()

    for idx in indices:
        ean = str(df.at[idx, COL_EAN])
        raw = df.at[idx, "_image_bytes"]
        if not isinstance(raw, bytes) or not raw:
            failed.add(ean)
            continue
        try:
            new_bytes, ext, (w, h) = upscale_to_min_side(raw, min_side)
        except Exception as exc:
            logger.warning("Nie udało się powiększyć EAN %s: %s", ean, exc)
            failed.add(ean)
            continue

        df.at[idx, "_image_bytes"] = new_bytes
        df.at[idx, COL_RESOLUTION] = f"{w}×{h}"
        df.at[idx, COL_FILE_SIZE] = _format_size(len(new_bytes))
        df.at[idx, "_was_upscaled"] = True

        new_ext = ext.lstrip(".").upper()
        old_ext = str(df.at[idx, COL_EXTENSION] or "").upper()
        same_family = new_ext in ("JPG", "JPEG") and old_ext in ("JPG", "JPEG")
        if new_ext != old_ext and not same_family:
            df.at[idx, COL_EXTENSION] = new_ext
        done += 1

    return done, failed


def _optimize_pending(state: AppState, accepted_ok: pd.DataFrame) -> pd.DataFrame:
    """
    Przed eksportem dopasowuje optymalizację do ręcznych zmian: grafiki, które
    odrzuciliśmy (więc nie były optymalizowane), a użytkownik je potem
    zaakceptował, zostają zoptymalizowane teraz.
    """
    df = state.results_df
    if df is None or "_opt_checked" not in df.columns:
        return accepted_ok

    pending = accepted_ok.index[~accepted_ok["_opt_checked"].astype(bool)]
    if len(pending) == 0:
        return accepted_ok

    new_df, _ = optimize_dataframe(
        df, config=state.optimization_config, only_index=set(pending)
    )
    state.results_df = new_df
    return new_df.loc[accepted_ok.index]


def _fetch_urls(
    eans: list[str],
) -> Optional[dict[str, dict]]:
    """Fetch EAN→{urls, name} mapping. Returns None on error."""
    with st.spinner(f"Wysyłanie {len(eans)} EAN-ów do Power Automate..."):
        try:
            ean_url_map = fetch_ean_urls_batch(eans, WEBHOOK_URL_FETCH, BATCH_SIZE)
            logger.info("Otrzymano mapowanie dla %d EAN-ów", len(ean_url_map))
        except Exception as exc:
            st.error(f"❌ {user_error_message(exc)}")
            logger.exception("Błąd fetch_ean_urls_batch")
            return None

    total_urls = sum(len(v["urls"]) for v in ean_url_map.values())
    st.success(f"✅ Odebrano {total_urls} URL-i dla {len(ean_url_map)} EAN-ów.")
    return ean_url_map


def _analyze_and_optimize(
    eans: list[str],
    ean_url_map: dict[str, dict],
    opt_config: OptimizationConfig,
    min_side: int,
    upscale: bool,
) -> Optional[tuple[pd.DataFrame, Optional[OptimizationSummary], set[str]]]:
    """
    Pipeline: pobranie i analiza → filtr minimalnego boku (z opcjonalnym
    powiększeniem) → optymalizacja WYŁĄCZNIE zaakceptowanych grafik.

    Zwraca (DataFrame, OptimizationSummary | None, rejected_eans)
    albo None w razie błędu.
    """
    with st.spinner("Pobieranie, filtrowanie i optymalizacja grafik..."):
        progress_bar = st.progress(0.0)

        def on_download(done: int, total: int) -> None:
            progress_bar.progress(min(1.0, 0.6 * done / max(total, 1)))

        try:
            records = analyze_images_parallel(
                eans=eans,
                ean_url_map=ean_url_map,
                progress_callback=on_download,
            )
        except Exception as exc:
            st.error(f"❌ {user_error_message(exc)}")
            logger.exception("Błąd analyze_images_parallel")
            return None

        df = normalize_columns(pd.DataFrame(records))

        summary: Optional[OptimizationSummary] = None
        rejected: set[str] = set()
        n_upscaled = 0

        if not df.empty:
            # Oryginalne metadane (do porównania przed → po)
            df[COL_RESOLUTION_BEFORE] = df[COL_RESOLUTION].copy()
            df[COL_FILE_SIZE_BEFORE] = df[COL_FILE_SIZE].copy()
            df[COL_EXTENSION_BEFORE] = df[COL_EXTENSION].copy()
            df["_was_upscaled"] = False

            # 1) Filtr minimalnego boku — PRZED optymalizacją
            rejected, to_upscale = _classify_by_min_side(df, min_side, upscale)

            # 2) Powiększenie „prawie wystarczających” grafik
            if to_upscale:
                progress_bar.progress(0.65)
                n_upscaled, failed = _apply_upscale(df, to_upscale, min_side)
                rejected |= failed

            # 3) Optymalizacja tylko zaakceptowanych (OK i nieodrzuconych)
            keep_idx = set(
                df.index[
                    (df[COL_STATUS] == "OK")
                    & ~df[COL_EAN].astype(str).isin(rejected)
                ]
            )

            def on_optimize(done: int, total: int) -> None:
                progress_bar.progress(min(1.0, 0.7 + 0.3 * done / max(total, 1)))

            df, summary = optimize_dataframe(
                df,
                config=opt_config,
                progress_callback=on_optimize,
                only_index=keep_idx,
            )

        progress_bar.progress(1.0)

    # Podsumowanie
    if COL_STATUS in df.columns and not df.empty:
        ok_mask = df[COL_STATUS] == "OK"
        ok_count = int(ok_mask.sum())
        n_rejected = int((ok_mask & df[COL_EAN].astype(str).isin(rejected)).sum())
        parts = [f"Pobrano **{ok_count}** grafik", f"odrzucono **{n_rejected}**"]
        if n_upscaled:
            parts.append(f"powiększono **{n_upscaled}**")
        if summary and summary.optimized > 0:
            parts.append(
                f"zoptymalizowano **{summary.optimized}** "
                f"(−{summary.total_saved_kb:.0f} KB, {summary.total_saved_pct:.1f}%)"
            )
        st.success("✅ " + " · ".join(parts))

    return df, summary, rejected


def render_copy_button(text: str, count: int, label: str = "📋 Skopiuj EAN-y") -> None:
    """
    Przycisk kopiujący tekst do schowka (st.button nie ma dostępu do schowka
    przeglądarki). navigator.clipboard + awaryjnie execCommand('copy'), który
    działa także w iframe bez uprawnień clipboard-write.
    """
    payload = json.dumps(text).replace("</", "<\\/")
    html = """
    <style>
      html, body { margin: 0; background: transparent; }
      button {
        width: 100%; height: 40px; box-sizing: border-box; cursor: pointer;
        font: 500 14px/1 "Source Sans Pro", -apple-system, "Segoe UI", sans-serif;
        color: #e5e7eb; background: rgba(255,255,255,0.05);
        border: 1px solid rgba(255,255,255,0.18); border-radius: 8px;
        transition: background .15s, border-color .15s;
      }
      button:hover { background: rgba(139,92,246,0.18); border-color: #8b5cf6; }
      button.ok { border-color: #22c55e; color: #86efac; }
      button.err { border-color: #ef4444; color: #fca5a5; }
    </style>
    <button id="b">__LABEL__</button>
    <script>
      const text = __PAYLOAD__;
      const btn = document.getElementById("b");
      const original = btn.textContent;
      function fallbackCopy() {
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed"; ta.style.opacity = "0";
        document.body.appendChild(ta);
        ta.focus(); ta.select();
        let ok = false;
        try { ok = document.execCommand("copy"); } catch (e) {}
        document.body.removeChild(ta);
        return ok;
      }
      btn.addEventListener("click", async () => {
        let ok = false;
        try { await navigator.clipboard.writeText(text); ok = true; }
        catch (e) { ok = fallbackCopy(); }
        btn.className = ok ? "ok" : "err";
        btn.textContent = ok ? "✓ Skopiowano (__COUNT__)" : "⚠ Nie udało się skopiować";
        setTimeout(() => { btn.className = ""; btn.textContent = original; }, 2000);
      });
    </script>
    """
    html = (
        html.replace("__LABEL__", html_escape(label))
        .replace("__PAYLOAD__", payload)
        .replace("__COUNT__", str(count))
    )
    if hasattr(st, "iframe"):  # nowsze Streamlit: components.v1.html jest wycofywane
        st.iframe(html, height=44)
    else:
        components.html(html, height=44)


def _render_results(state: AppState) -> None:
    """Render results, optimization summary, and export sections."""
    df = state.results_df

    if df is None:
        return

    if df.empty:
        st.info("Nie znaleziono żadnych grafik dla podanych EAN-ów.")
        return

    # ── Results card ──────────────────────────────────────────────────
    st.markdown(
        '<div class="section-card" id="wyniki-top">'
        '<div class="section-title">'
        '<span class="step-number">2</span> Wyniki analizy'
        "</div>",
        unsafe_allow_html=True,
    )

    stats = compute_stats(df, state.rejected_eans)
    st.markdown(render_stats_html(stats), unsafe_allow_html=True)

    # Show optimization summary if we have one
    if state.optimization_summary and state.optimized:
        _render_optimization_summary(state.optimization_summary)

    filtered_df = df.copy()

    # ── Compact top bar: all elements in one single row ────────────────
    # st.empty() lets us fill the count column AFTER filtering (chicken-and-egg fix).
    _count_col, _cb_col1, _cb_col2, _spacer = st.columns([2.8, 1.6, 1.8, 4], gap="small")
    _count_placeholder = _count_col.empty()

    with _cb_col1:
        show_rejected = st.checkbox("Pokaż odrzucone", value=False)
    with _cb_col2:
        show_missing = st.checkbox("Pokaż brak grafik", value=False)

    if not show_rejected:
        filtered_df = filtered_df[
            ~filtered_df[COL_EAN].isin(state.rejected_eans)
        ]
    if not show_missing:
        filtered_df = filtered_df[
            filtered_df[COL_STATUS] != "brak obrazu"
        ]

    # Pagination state
    total_items = len(filtered_df)
    total_pages = max(1, (total_items + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)

    # Clamp page stored in session_state when filters change
    _page_key = "pagination_page"
    if _page_key not in st.session_state:
        st.session_state[_page_key] = 1
    page = max(1, min(st.session_state[_page_key], total_pages))
    st.session_state[_page_key] = page

    # Now fill the placeholder — same visual row as the checkboxes
    _page_info = (
        f" &nbsp;·&nbsp; str.&nbsp;<strong style='color:var(--text-primary)'>{page}</strong>"
        f"&thinsp;/&thinsp;<strong style='color:var(--text-primary)'>{total_pages}</strong>"
        if total_pages > 1 else ""
    )
    _count_placeholder.markdown(
        f"<p style='color:var(--text-secondary);font-size:0.82rem;"
        f"margin:0;line-height:1.6rem;white-space:nowrap;'>"
        f"Wyświetlono&nbsp;<strong style='color:var(--text-primary)'>{total_items}</strong>&nbsp;grafik"
        f"{_page_info}</p>",
        unsafe_allow_html=True,
    )

    start_idx = (page - 1) * ITEMS_PER_PAGE
    page_df = filtered_df.iloc[start_idx : start_idx + ITEMS_PER_PAGE]

    rows_list = list(page_df.iterrows())

    def make_toggle_callback(ean: str):
        def callback():
            if ean in state.rejected_eans:
                state.rejected_eans.discard(ean)
            else:
                state.rejected_eans.add(ean)
        return callback

    for i in range(0, len(rows_list), CARDS_PER_ROW):
        cols = st.columns(CARDS_PER_ROW, gap="small")
        for j in range(CARDS_PER_ROW):
            if i + j < len(rows_list):
                idx, row = rows_list[i + j]
                ean_value = str(row[COL_EAN])
                is_rejected = ean_value in state.rejected_eans

                with cols[j]:
                    st.markdown(
                        render_product_card_html(row, is_rejected),
                        unsafe_allow_html=True,
                    )
                    if str(row.get(COL_STATUS, "")) == "OK":
                        st.checkbox(
                            "🗑 Odrzuć",
                            key=f"rej_{ean_value}",
                            value=is_rejected,
                            on_change=make_toggle_callback(ean_value),
                        )

    # Bottom pagination control
    if total_pages > 1:
        st.markdown(
            "<div style='margin-top:1.5rem;border-top:1px solid var(--border);padding-top:1rem'></div>",
            unsafe_allow_html=True,
        )

        def _set_page(target: int) -> None:
            st.session_state[_page_key] = max(1, min(int(target), total_pages))

        def _on_page_input() -> None:
            _set_page(st.session_state["num_page_input"])

        # Pole numeru strony ma własny stan (key) — bez tej synchronizacji
        # po kliknięciu „Następna” cofało stronę do starej wartości pola.
        st.session_state["num_page_input"] = page

        # Jeden równy rząd: [← Poprzednia] [ 2 ] z N [Następna →]
        _, c_prev, c_num, c_total, c_next, _ = st.columns(
            [2.2, 1.7, 1.1, 1.1, 1.7, 2.2], gap="small"
        )
        with c_prev:
            st.button(
                "← Poprzednia",
                key="btn_prev_page",
                use_container_width=True,
                disabled=(page <= 1),
                on_click=_set_page,
                args=(page - 1,),
            )
        with c_num:
            st.number_input(
                "Numer strony",
                min_value=1,
                max_value=total_pages,
                step=1,
                key="num_page_input",
                label_visibility="collapsed",
                on_change=_on_page_input,
            )
        with c_total:
            st.markdown(
                f"<p style='color:var(--text-secondary);font-size:0.9rem;"
                f"line-height:2.5rem;margin:0;white-space:nowrap'>"
                f"z <strong style='color:var(--text-primary)'>{total_pages}</strong></p>",
                unsafe_allow_html=True,
            )
        with c_next:
            st.button(
                "Następna →",
                key="btn_next_page",
                use_container_width=True,
                disabled=(page >= total_pages),
                on_click=_set_page,
                args=(page + 1,),
            )

    st.markdown("</div>", unsafe_allow_html=True)

    # ── Export card ───────────────────────────────────────────────────
    _render_export(df, state)


def _render_optimization_summary(summary: OptimizationSummary) -> None:
    """Displays a compact optimization summary inline in results."""
    with st.expander(
        f"Podsumowanie optymalizacji — zaoszczędzono **{summary.total_saved_kb:.0f} KB** "
        f"({summary.total_saved_pct:.1f}%)",
        expanded=False,
    ):
        st.markdown(
            f"""
            <div class="stat-row" style="margin-bottom:1rem">
                <div class="stat-box green">
                    <div class="stat-icon">⚡</div>
                    <div class="stat-label">Zoptymalizowane</div>
                    <div class="stat-value green">{summary.optimized}</div>
                </div>
                <div class="stat-box blue">
                    <div class="stat-icon">📐</div>
                    <div class="stat-label">Przeskalowane</div>
                    <div class="stat-value blue">{summary.resized_count}</div>
                </div>
                <div class="stat-box orange">
                    <div class="stat-icon">🗜️</div>
                    <div class="stat-label">Skompresowane</div>
                    <div class="stat-value orange">{summary.compressed_count}</div>
                </div>
                <div class="stat-box default">
                    <div class="stat-icon">🔄</div>
                    <div class="stat-label">Skonwertowane</div>
                    <div class="stat-value">{summary.converted_count}</div>
                </div>
                <div class="stat-box green">
                    <div class="stat-icon">💾</div>
                    <div class="stat-label">Oszczędność</div>
                    <div class="stat-value green">{summary.total_saved_kb:.0f} KB</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if summary.results:
            details = []
            for r in summary.results:
                if r.skipped and not r.error:
                    continue
                info = []
                if r.was_resized:
                    info.append(f"📐 {r.original_width}×{r.original_height}→{r.optimized_width}×{r.optimized_height}")
                if r.was_compressed:
                    info.append(f"🗜️ -{r.size_reduction_pct:.0f}%")
                if r.was_converted:
                    info.append(f"🔄 {r.original_format}→{r.optimized_format}")
                if r.error:
                    info.append(f"❌ {r.error}")
                if info:
                    details.append({
                        "EAN": r.ean,
                        "Przed": f"{r.original_size_bytes / 1024:.1f} KB",
                        "Po": f"{r.optimized_size_bytes / 1024:.1f} KB",
                        "Oszczędność": f"{r.size_saved_kb:.1f} KB",
                        "Zmiany": " · ".join(info),
                    })

            if details:
                st.dataframe(
                    pd.DataFrame(details),
                    use_container_width=True,
                    hide_index=True,
                )


def _render_export(df: pd.DataFrame, state: AppState) -> None:
    """Render OneDrive export section and missing EANs list."""
    accepted_df = df[~df[COL_EAN].isin(state.rejected_eans)]
    accepted_ok = accepted_df[accepted_df[COL_STATUS] == "OK"]

    missing_eans_df = df[df[COL_STATUS] == "brak obrazu"]
    missing_auto = missing_eans_df[COL_EAN].tolist()
    missing_rejected = [e for e in state.rejected_eans if e not in set(missing_auto)]
    missing_eans_list = missing_auto + missing_rejected

    st.markdown(
        '<div class="section-card">'
        '<div class="section-title">'
        '<span class="step-number">3</span> Eksport do OneDrive'
        "</div>",
        unsafe_allow_html=True,
    )

    export_col, missing_col = st.columns(2, gap="large")

    with export_col:
        st.markdown("#### Eksport zaakceptowanych grafik")
        st.metric("Zaakceptowane grafiki (OK)", len(accepted_ok))

        if state.export_done:
            st.success("Grafiki zostały wysłane do OneDrive!")

        if not accepted_ok.empty:
            if st.button("Wyślij do OneDrive", use_container_width=True):
                with st.spinner("Eksportowanie do OneDrive..."):
                    try:
                        export_df = _optimize_pending(state, accepted_ok)
                        result = export_to_onedrive(
                            accepted_df=export_df,
                            webhook_url=WEBHOOK_URL_ONEDRIVE,
                        )
                        state.export_done = True
                        st.success(
                            f"✅ Wysłano {result['sent']} grafik. "
                            f"Błędy: {result['errors']}."
                        )
                        logger.info("Export done: %s", result)
                    except Exception as exc:
                        st.error(f"❌ {user_error_message(exc)}")
                        logger.exception("Błąd export_to_onedrive")
        else:
            st.info("Brak zaakceptowanych grafik z statusem OK do eksportu.")

    with missing_col:
        st.markdown("#### EAN-y bez grafiki / odrzucone")

        if missing_eans_list:
            missing_eans_text = "\n".join(missing_eans_list)
            n_auto = len(missing_auto)
            n_rejected_only = len(missing_rejected)
            breakdown_parts = []
            if n_auto:
                breakdown_parts.append(f"{n_auto} bez grafiki")
            if n_rejected_only:
                breakdown_parts.append(f"{n_rejected_only} odrzuconych")
            breakdown_str = " + ".join(breakdown_parts)

            st.markdown(
                f"""
                <div class="missing-eans-box">
                    <div class="missing-eans-header">
                        Lista do uzupełnienia:
                        <span class="missing-eans-count">{len(missing_eans_list)}</span>
                        EAN-ów
                        <span style="font-size:0.75rem;opacity:0.7;margin-left:0.5rem">({breakdown_str})</span>
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )

            st.code(missing_eans_text, language=None)

            btn1, btn2 = st.columns(2)
            with btn1:
                render_copy_button(missing_eans_text, len(missing_eans_list))
            with btn2:
                st.download_button(
                    "⬇️ Pobierz jako TXT",
                    data=missing_eans_text.encode("utf-8"),
                    file_name="brakujace_eany.txt",
                    mime="text/plain",
                    use_container_width=True,
                )
        else:
            st.success("🎉 Wszystkie EAN-y mają przypisane grafiki!")
            st.markdown(
                """
                <div style="text-align:center;padding:2rem;color:var(--text-muted)">
                    <p>Nie znaleziono żadnych EAN-ów bez grafiki.</p>
                </div>
                """,
                unsafe_allow_html=True,
            )

    st.markdown("</div>", unsafe_allow_html=True)


# ── Entry point ────────────────────────────────────────────────────────────
if __name__ == "__main__":
    main()
