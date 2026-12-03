#!/usr/bin/env python3
"""
╔══════════════════════════════════════════════════════════════════╗
║         GBP Multi-Sede Scheduler                                 ║
║  Legge ristoranti.csv e pubblica post su ogni sede GBP           ║
╚══════════════════════════════════════════════════════════════════╝

FLUSSO:
  1. Legge ristoranti.csv (lista sedi + keyword + cta_url)
  2. Per ogni sede: genera posts_[nome].csv con Claude SDK
  3. Naviga al profilo GBP della sede
  4. Pubblica tutti i post

SETUP:
    pip install playwright
    python3 -m playwright install chrome

USO:
    python gbp_multi.py --client <slug>
"""

import argparse
import asyncio
import csv
import logging
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
load_dotenv()

import gbp_state
from gbp_validate import check_and_exit
from gbp_selectors import SELECTORS
from gbp_generator import generate_and_save_csv, generate_posts, build_utm_url
from gbp_image import prepare_image

try:
    from playwright.async_api import async_playwright, TimeoutError as PlaywrightTimeout
except ImportError:
    print("❌ Esegui: pip install playwright && python3 -m playwright install chrome")
    sys.exit(1)

# ──────────────────────────────────────────────────────────────────
RISTORANTI_CSV  = "ristoranti.csv"
CHROME_PROFILE  = os.getenv("GBP_CHROME_PROFILE", "./chrome-profile")
GBP_LOCATIONS   = "https://business.google.com/locations"
DATA_INIZIO     = os.getenv("GBP_DATA_INIZIO", "2026-05-05")
DELAY_POST      = int(os.getenv("GBP_DELAY_POST", "5"))
HEADLESS        = os.getenv("GBP_HEADLESS", "false").lower() == "true"
# ──────────────────────────────────────────────────────────────────

MONTHS_IT = {"gennaio":1,"febbraio":2,"marzo":3,"aprile":4,"maggio":5,"giugno":6,
             "luglio":7,"agosto":8,"settembre":9,"ottobre":10,"novembre":11,"dicembre":12}
MONTHS_EN = {"january":1,"february":2,"march":3,"april":4,"may":5,"june":6,
             "july":7,"august":8,"september":9,"october":10,"november":11,"december":12}


def setup_logging(run_ts: str) -> logging.Logger:
    """Configura logging: console INFO + file DEBUG."""
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    log_file = log_dir / f"gbp_{run_ts[:10]}.log"

    logger = logging.getLogger("gbp")
    logger.setLevel(logging.DEBUG)

    if not logger.handlers:
        # Console: INFO
        ch = logging.StreamHandler()
        ch.setLevel(logging.INFO)
        ch.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(ch)

        # File: DEBUG
        fh = logging.FileHandler(log_file, encoding="utf-8")
        fh.setLevel(logging.DEBUG)
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(fh)

    return logger


def parse_month_header(text: str):
    """Converte 'April 2026' o 'Aprile 2026' → (mese, anno)"""
    parts = text.strip().lower().split()
    if len(parts) < 2:
        return None
    month = MONTHS_EN.get(parts[0]) or MONTHS_IT.get(parts[0])
    try:
        return (month, int(parts[-1])) if month else None
    except ValueError:
        return None


async def find_el(ctx, selectors: list, timeout: int = 6000):
    """Prova più selettori, ritorna il primo visibile."""
    chunk = max(1, timeout // len(selectors))
    for sel in selectors:
        try:
            el = ctx.locator(sel).first
            await el.wait_for(state="visible", timeout=chunk)
            return el
        except PlaywrightTimeout:
            continue
    return None


async def get_post_frame(page):
    """Trova il frame (iframe) che contiene il form del post."""
    for idx in [1, 0, 2]:
        try:
            iframe = page.locator("iframe").nth(idx)
            await iframe.wait_for(state="attached", timeout=3000)
            frame = await iframe.content_frame()
            if frame:
                await frame.locator("textarea, [contenteditable]").first.wait_for(timeout=2000)
                return frame
        except Exception:
            continue
    return None


async def navigate_calendar(frame, month: int, year: int, logger: logging.Logger, max_steps: int = 30):
    """Naviga il calendario al mese/anno target."""
    for _ in range(max_steps):
        try:
            header = frame.locator(", ".join(SELECTORS["CALENDAR_HEADING"])).first
            text = await header.inner_text(timeout=3000)
            parsed = parse_month_header(text)
            if not parsed:
                break
            cur_m, cur_y = parsed
            if cur_m == month and cur_y == year:
                return True
            if (cur_y, cur_m) < (year, month):
                btn = frame.locator(", ".join(SELECTORS["NEXT_MONTH_BTN"])).first
            else:
                btn = frame.locator(", ".join(SELECTORS["PREV_MONTH_BTN"])).first
            await btn.click(force=True)
            await asyncio.sleep(0.4)
        except Exception as e:
            logger.warning(f"    ⚠️  Calendario: {e}")
            break
    return False


async def pick_date_time(frame, dt: datetime, logger: logging.Logger):
    """Seleziona data e ora nel date picker di GBP."""
    await navigate_calendar(frame, dt.month, dt.year, logger)
    await asyncio.sleep(0.3)
    day_btn = await find_el(frame, [
        f'button[data-date*="{dt.year}-{str(dt.month).zfill(2)}-{str(dt.day).zfill(2)}"]',
        f'[data-day="{dt.day}"]:not([aria-disabled="true"])',
    ], timeout=5000)
    if day_btn:
        await day_btn.click()
        await asyncio.sleep(0.3)
    else:
        logger.warning(f"    ⚠️  Giorno {dt.day} non trovato")
    for selectors, value in [
        (SELECTORS["HOUR_INPUT"], str(dt.hour).zfill(2)),
        (SELECTORS["MINUTE_INPUT"], str(dt.minute).zfill(2)),
    ]:
        field = await find_el(frame, selectors, timeout=3000)
        if field:
            await field.triple_click()
            await field.fill(value)


async def get_location_id_from_page(page) -> str:
    """Estrae l'ID della sede dalle iframe src sulla pagina."""
    import re as _re
    # Cerca negli iframe già caricati come frame Playwright
    for f in page.frames:
        m = _re.search(r'/local/business/(\d+)/', f.url)
        if m:
            return m.group(1)
    # Cerca negli attributi src degli iframe nel DOM
    try:
        iframes = await page.locator('iframe[src*="/local/business/"]').all()
        for iframe in iframes:
            src = await iframe.get_attribute('src') or ""
            m = _re.search(r'/local/business/(\d+)/', src)
            if m:
                return m.group(1)
    except Exception:
        pass
    # Cerca nell'URL della pagina corrente
    m = _re.search(r'/locations?/(\d+)', page.url)
    if m:
        return m.group(1)
    return ""


async def publish_post(
    page,
    post: dict,
    logger: logging.Logger,
    run_ts: str,
    location: str,
    index: int,
) -> bool:
    """
    Pubblica o programma un singolo post su GBP.
    Naviga direttamente alla URL del form per evitare problemi di iframe overlay.
    """
    title       = post.get("title", "").strip()
    description = post.get("description", "").strip()
    date_str    = post.get("date", "").strip()
    image_path  = post.get("image", "").strip()
    cta_url     = post.get("cta_url", "").strip()
    cta_type    = post.get("cta_type", "Learn more").strip()
    post_type   = post.get("post_type", "update").strip().lower()
    offer_start = post.get("offer_start", "").strip()
    offer_end   = post.get("offer_end", "").strip()
    coupon_code = post.get("coupon_code", "").strip()

    if not description:
        logger.warning("    ⚠️  Descrizione vuota, salto.")
        return False

    slug = (title or description)[:30].replace(" ", "_").replace("/", "-")

    async def save_failure_artifacts(reason: str) -> None:
        artifact_dir = Path("logs") / f"run_{run_ts}" / location / f"{index}_{slug}"
        artifact_dir.mkdir(parents=True, exist_ok=True)
        try:
            await page.screenshot(path=str(artifact_dir / "screenshot.png"))
        except Exception:
            pass
        (artifact_dir / "error.txt").write_text(reason, encoding="utf-8")

    try:
        location_id = await get_location_id_from_page(page)
        form_opened = False
        frame = page

        if location_id:
            form_path = "offers" if post_type == "offer" else "updates"
            # I parametri ?knm=0&ih=lu&origin=... abilitano il form completo con sezione CTA
            form_url = (
                f"https://business.google.com/local/business/{location_id}"
                f"/promote/{form_path}/add"
                f"?knm=0&ih=lu&origin=https%3A%2F%2Fwww.google.com&hl=it"
            )
            await page.goto(form_url, wait_until="domcontentloaded")
            await asyncio.sleep(2)
            desc_check = await find_el(page, SELECTORS["DESCRIPTION_TEXTAREA"], timeout=5000)
            if desc_check:
                form_opened = True
                frame = page

        # Fallback: click sul bottone nella pagina sede + cerca iframe
        if not form_opened:
            add_btn = await find_el(page, SELECTORS["ADD_UPDATE_BUTTON"], timeout=5000)
            if not add_btn:
                msg = "Bottone 'Aggiungi aggiornamento' non trovato e location_id non estratto"
                logger.error(f"    ❌ {msg}")
                await save_failure_artifacts(msg)
                return False
            await add_btn.click(force=True)
            await asyncio.sleep(3)
            for f in page.frames:
                if "/promote/" in f.url:
                    frame = f
                    form_opened = True
                    break
            if not form_opened:
                desc_check = await find_el(page, SELECTORS["DESCRIPTION_TEXTAREA"], timeout=4000)
                if desc_check:
                    frame = page
                    form_opened = True
            if not form_opened:
                msg = "Form non trovato"
                logger.error(f"    ❌ {msg}")
                await save_failure_artifacts(msg)
                return False

        # Seleziona tipo Offer se richiesto
        if post_type == "offer":
            offer_tab = await find_el(frame, SELECTORS["OFFER_TAB"], timeout=4000)
            if offer_tab:
                await offer_tab.click()
                await asyncio.sleep(1)

        # Titolo (obbligatorio per Offer)
        if title and post_type == "offer":
            title_el = await find_el(frame, SELECTORS["OFFER_TITLE_INPUT"], timeout=2000)
            if title_el:
                await title_el.click()
                await title_el.fill(title)
                await asyncio.sleep(0.3)

        desc_el = await find_el(frame, SELECTORS["DESCRIPTION_TEXTAREA"])
        if desc_el:
            await desc_el.click()
            await desc_el.fill(description)
            await asyncio.sleep(0.3)

        if image_path:
            try:
                image_path = str(prepare_image(image_path))
            except Exception as img_err:
                logger.warning(f"    ⚠️  Preprocessing immagine fallito: {img_err}")
                image_path = ""
        if image_path and Path(image_path).exists():
            logger.info(f"    📷 Carico immagine: {image_path}")
            uploaded = False
            # Metodo 1: imposta direttamente il file sull'input nascosto
            try:
                file_input = frame.locator('input[type="file"]').first
                await file_input.wait_for(state="attached", timeout=5000)
                await file_input.set_input_files(image_path)
                await asyncio.sleep(4)
                logger.info(f"    ✅ Immagine caricata (input diretto)")
                uploaded = True
            except Exception as e1:
                logger.warning(f"    ⚠️  input[type=file] fallito: {e1}")

            # Metodo 2: clicca il bottone "Aggiungi foto" → file chooser
            if not uploaded:
                try:
                    photo_btn = await find_el(frame, SELECTORS["PHOTO_BUTTON"], timeout=4000)
                    if photo_btn:
                        async with page.expect_file_chooser(timeout=6000) as fc_info:
                            await photo_btn.click()
                        fc = await fc_info.value
                        await fc.set_files(image_path)
                        await asyncio.sleep(4)
                        logger.info(f"    ✅ Immagine caricata (file chooser)")
                        uploaded = True
                    else:
                        logger.warning(f"    ⚠️  Bottone foto non trovato")
                except Exception as e2:
                    logger.warning(f"    ⚠️  File chooser fallito: {e2}")

        if cta_url:
            try:
                await frame.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await asyncio.sleep(1)
            except Exception:
                pass

            cta_type_map = {
                "book":       "Prenota",
                "order":      "Ordina online",
                "buy":        "Acquista",
                "learn more": "Scopri di più",
                "sign up":    "Iscriviti",
                "call":       "Chiama ora",
            }
            option_label = cta_type_map.get(cta_type.lower(), cta_type)

            try:
                # Step 1: clicca il chip "Pulsante" — è un <button> nel frame
                chip = frame.locator('button:has-text("Pulsante")').first
                await chip.wait_for(state="visible", timeout=5000)
                await chip.click()
                logger.info("    ✅ Chip Pulsante cliccato")
                await asyncio.sleep(1.5)

                # Step 2: il dropdown appare mostrando "Nessuno"
                # Cliccalo per aprire, poi seleziona l'opzione giusta
                nessuno = frame.get_by_text("Nessuno", exact=True).first
                await nessuno.wait_for(state="visible", timeout=3000)
                await nessuno.click()
                await asyncio.sleep(0.8)

                opt = frame.get_by_text(option_label, exact=True).first
                await opt.wait_for(state="visible", timeout=3000)
                await opt.click()
                logger.info(f"    ✅ CTA tipo: {option_label}")
                await asyncio.sleep(0.5)

                # Step 3: compila il campo URL (appare dopo aver selezionato il tipo)
                url_input = frame.locator(
                    'input[placeholder*="Link"], input[placeholder*="link"], '
                    'input[placeholder*="http"], input[placeholder*="URL"], '
                    'input[type="url"]'
                ).first
                await url_input.wait_for(state="visible", timeout=3000)
                await url_input.fill(cta_url)
                logger.info(f"    ✅ CTA link: {cta_url}")

            except Exception as e:
                logger.warning(f"    ⚠️  CTA non impostato: {e}")

        # Date e coupon per post Offer
        if post_type == "offer":
            if offer_start:
                try:
                    dt_s = datetime.strptime(offer_start, "%Y-%m-%d")
                    start_el = await find_el(frame, SELECTORS["OFFER_START_DATE"], timeout=3000)
                    if start_el:
                        await start_el.triple_click()
                        await start_el.fill(dt_s.strftime("%m/%d/%Y"))
                        await asyncio.sleep(0.3)
                except ValueError:
                    logger.warning(f"    ⚠️  offer_start formato non valido: {offer_start}")

            if offer_end:
                try:
                    dt_e = datetime.strptime(offer_end, "%Y-%m-%d")
                    end_el = await find_el(frame, SELECTORS["OFFER_END_DATE"], timeout=3000)
                    if end_el:
                        await end_el.triple_click()
                        await end_el.fill(dt_e.strftime("%m/%d/%Y"))
                        await asyncio.sleep(0.3)
                except ValueError:
                    logger.warning(f"    ⚠️  offer_end formato non valido: {offer_end}")

            if coupon_code:
                coupon_el = await find_el(frame, SELECTORS["OFFER_COUPON_INPUT"], timeout=3000)
                if coupon_el:
                    await coupon_el.fill(coupon_code)
                    await asyncio.sleep(0.3)

        if date_str:
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d %H:%M")
                sched_el = await find_el(frame, SELECTORS["SCHEDULE_TOGGLE"], timeout=4000)
                if sched_el:
                    await sched_el.click()
                    await asyncio.sleep(0.5)
                    await pick_date_time(frame, dt, logger)
                else:
                    logger.warning("    ⚠️  Opzione 'Programma' non trovata, pubblico subito")
            except ValueError:
                logger.warning(f"    ⚠️  Formato data non valido: {date_str}")

        publish_btn = await find_el(frame, SELECTORS["PUBLISH_BUTTON"], timeout=5000)
        if publish_btn:
            await publish_btn.click()
            await asyncio.sleep(4)
            logger.info(f"    ✅ Pubblicato: {(title or description)[:55]}")


            return True
        msg = "Bottone 'Pubblica' non trovato"
        logger.error(f"    ❌ {msg}")
        await save_failure_artifacts(msg)
        return False

    except Exception as e:
        msg = f"Errore imprevisto: {e}"
        logger.error(f"    ❌ {msg}")
        await save_failure_artifacts(msg)
        return False


async def publish_with_retry(
    page,
    post: dict,
    post_id: str,
    logger: logging.Logger,
    run_ts: str,
    location: str,
    index: int,
    max_attempts: int = 3,
) -> bool:
    """
    Tenta di pubblicare un post con backoff esponenziale.
    Attese: 5s dopo il 1° fallimento, 15s dopo il 2°.
    """
    delays = [0, 5, 15]
    for attempt in range(1, max_attempts + 1):
        if attempt > 1:
            wait = delays[attempt - 1]
            logger.warning(f"    ⏳ Tentativo {attempt}/{max_attempts} dopo {wait}s...")
            await asyncio.sleep(wait)
            await page.reload(wait_until="domcontentloaded")
            await asyncio.sleep(2)
        success = await publish_post(page, post, logger, run_ts, location, index)
        if success:
            gbp_state.update_post(post_id, "published")
            return True
    gbp_state.update_post(post_id, "failed", error=f"Fallito dopo {max_attempts} tentativi")
    return False


def genera_csv_per_sede(nome: str, citta: str, quartiere: str, keywords: str, cta_url: str, data_inizio: str, logger: logging.Logger) -> Optional[str]:
    """
    Genera il CSV dei post per una sede tramite Anthropic SDK.
    Applica UTM auto-generati a ciascun cta_url prima di salvare.
    """
    import csv as csv_module
    logger.info(f"  🤖 Anthropic SDK genera post per {nome}...")
    try:
        posts = generate_posts(nome, citta, quartiere, keywords, cta_url, data_inizio)
        primary_keyword = keywords.split(",")[0].strip() if keywords else nome

        # Applica UTM a ogni post
        for post in posts:
            base = post.get("cta_url") or cta_url
            if base:
                post["cta_url"] = build_utm_url(base, nome, post.get("title", ""), primary_keyword)

        slug = nome.replace(" ", "_").replace("|", "").replace("/", "").lower().strip("_")
        output_csv = f"posts_{slug}.csv"
        fieldnames = ["title", "description", "date", "image", "cta_url", "cta_type"]
        with open(output_csv, "w", newline="", encoding="utf-8") as f:
            writer = csv_module.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(posts)

        logger.info(f"  ✅ CSV salvato: {output_csv}")
        return output_csv
    except Exception as e:
        logger.error(f"  ❌ Errore generazione CSV: {e}")
        return None


async def processa_sede(page, ristorante: dict, csv_file: str, logger: logging.Logger, run_ts: str, group: str = "") -> tuple[int, int]:
    """Naviga al profilo GBP della sede e pubblica i post."""
    nome = ristorante["nome"]

    # ── Seleziona la sede dalla lista locations ──────────────────────
    await page.goto(GBP_LOCATIONS, wait_until="domcontentloaded")
    await asyncio.sleep(2)

    if group:
        await select_group(page, group, logger)

    sede_link = await find_el(page, [
        f'a:has-text("{nome}")',
        f'[aria-label*="{nome}" i]',
        f'td:has-text("{nome}")',
    ], timeout=8000)

    if sede_link:
        await sede_link.click()
        await asyncio.sleep(2)
    else:
        logger.warning(f"  ⚠️  Sede '{nome}' non trovata automaticamente, salto.")
        return 0, 0

    # ── Leggi e pubblica i post ──────────────────────────────────────
    with open(csv_file, newline="", encoding="utf-8") as f:
        posts = [r for r in csv.DictReader(f) if r.get("description", "").strip()]

    gbp_state.load_state(csv_file, nome, posts)

    total = len(posts)
    ok = fail = 0
    for i, post in enumerate(posts, 1):
        preview = post.get("title", post.get("description", ""))[:45]
        post_id = gbp_state.make_post_id(post.get("title", ""), post.get("date", ""), nome)

        if gbp_state.is_done(post_id):
            logger.info(f"    [{i}/{total}] ⏭️  Già pubblicato, salto: {preview}")
            continue

        logger.info(f"    [{i}/{total}] {preview}")
        success = await publish_with_retry(page, post, post_id, logger, run_ts, nome, i)
        if success:
            ok += 1
        else:
            fail += 1
        await page.goto(GBP_LOCATIONS, wait_until="domcontentloaded")
        await asyncio.sleep(DELAY_POST)
        if group:
            await select_group(page, group, logger)
        sede_link = await find_el(page, [f'a:has-text("{nome}")'], timeout=5000)
        if sede_link:
            await sede_link.click()
            await asyncio.sleep(2)

    return ok, fail


async def select_group(page, group: str, logger: logging.Logger) -> bool:
    """Clicca il dropdown gruppi e seleziona il gruppo indicato. Ritorna True se riuscito."""
    clicked = False
    try:
        btn = page.get_by_text("Non raggruppati", exact=False).first
        await btn.wait_for(state="visible", timeout=5000)
        await btn.click()
        clicked = True
    except Exception:
        pass

    if not clicked:
        el = await find_el(page, [
            '[aria-haspopup="listbox"]', '[aria-haspopup="menu"]',
            'div[role="combobox"]', 'button[aria-expanded]',
        ], timeout=4000)
        if el:
            await el.click()
            clicked = True

    if not clicked:
        return False

    await asyncio.sleep(1.5)
    group_lower = group.lower()

    # Prova via JavaScript (più affidabile su elementi React)
    found = await page.evaluate(f"""
        () => {{
            const items = [...document.querySelectorAll('li, [role="option"], [role="menuitem"]')];
            const target = items.find(el => el.innerText.toLowerCase().includes('{group_lower}'));
            if (target) {{ target.click(); return true; }}
            return false;
        }}
    """)
    if found:
        logger.info(f"  ✅ Gruppo '{group}' selezionato")
        await asyncio.sleep(2)
        return True

    # Fallback Playwright
    try:
        opt = page.get_by_text(group, exact=False).first
        await opt.wait_for(state="visible", timeout=3000)
        await opt.click()
        logger.info(f"  ✅ Gruppo '{group}' selezionato (fallback)")
        await asyncio.sleep(2)
        return True
    except Exception:
        pass

    logger.warning(f"  ⚠️  Gruppo '{group}' non trovato nel menu")
    return False


async def discover_sedi_from_page(page, logger: logging.Logger, group: str = "Miscusi GMB Account") -> list[dict]:
    """
    Scopre i nomi delle sedi dalla pagina business.google.com/locations.
    Clicca il dropdown gruppo (default: 'miscusi gmb') per filtrare le sedi corrette.
    Ritorna lista di dict con chiave 'nome'.
    """
    await page.goto(GBP_LOCATIONS, wait_until="domcontentloaded")
    await asyncio.sleep(3)

    # ── Seleziona il gruppo ───────────────────────────────────────────
    await select_group(page, group, logger)

    # ── Scrapa i nomi delle sedi dalla tabella ─────────────────────────
    await asyncio.sleep(2)
    sedi_names: set[str] = set()
    skip_words = {
        "business", "google", "aggiungi", "add", "home",
        "gestisci", "manage", "account", "tutte le sedi", "all locations",
        "logout", "accedi", "sign in", "sign out", "non raggruppati",
        "crea gruppo", "create group", "franchising", "attività", "stato",
    }

    # Prova prima con selettori specifici per link
    link_selectors = [
        'table tbody tr td:first-child a',
        'table td:first-child a',
        'tr td a',
        'a[href*="/location/"]',
        'a[href*="dashboard"]',
    ]
    for sel in link_selectors:
        try:
            elements = await page.locator(sel).all()
            for el in elements:
                name = (await el.inner_text()).strip().split('\n')[0].strip()
                if name and len(name) > 3 and not any(w in name.lower() for w in skip_words):
                    sedi_names.add(name)
            if sedi_names:
                break
        except Exception:
            continue

    # Fallback: celle di tabella senza anchor
    if not sedi_names:
        cell_selectors = [
            'table tbody tr td:first-child',
            'table td:first-child',
            'tr td:first-child',
        ]
        for sel in cell_selectors:
            try:
                elements = await page.locator(sel).all()
                for el in elements:
                    name = (await el.inner_text()).strip().split('\n')[0].strip()
                    if name and len(name) > 3 and not any(w in name.lower() for w in skip_words):
                        sedi_names.add(name)
                if sedi_names:
                    break
            except Exception:
                continue

    if not sedi_names:
        logger.error("❌ Nessuna sede trovata.")

    sedi = [{"nome": name} for name in sorted(sedi_names)]
    logger.info(f"  📍 Scoperte {len(sedi)} sedi: {[s['nome'] for s in sedi]}")
    return sedi


def read_sheet_with_cookies(sheet_url: str, chrome_profile_dir: str, logger) -> list:
    """Legge il Google Sheet come CSV usando i cookie del profilo Chrome (SQLite)."""
    import re, io as _io, sqlite3, shutil, tempfile, urllib.request, http.cookiejar

    match = re.search(r'/d/([a-zA-Z0-9_-]+)', sheet_url)
    if not match:
        raise ValueError(f"URL Google Sheet non valido: {sheet_url}")
    sheet_id = match.group(1)
    csv_url = f"https://docs.google.com/spreadsheets/d/{sheet_id}/export?format=csv&gid=0"
    logger.info(f"  📄 Leggo Google Sheet: {csv_url}")

    # Chrome cifra i cookie su macOS — leggiamo solo quelli non cifrati o usiamo il profilo Default
    cookie_db = Path(chrome_profile_dir) / "Default" / "Cookies"
    if not cookie_db.exists():
        # Prova il path diretto (profilo senza "Default")
        cookie_db = Path(chrome_profile_dir) / "Cookies"
    if not cookie_db.exists():
        raise FileNotFoundError(f"Cookie DB non trovato in {chrome_profile_dir}")

    # Copia il DB in tmp per evitare lock di Chrome
    tmp_db = Path(tempfile.mktemp(suffix=".db"))
    shutil.copy2(str(cookie_db), str(tmp_db))

    jar = http.cookiejar.CookieJar()
    try:
        conn = sqlite3.connect(str(tmp_db))
        rows = conn.execute(
            "SELECT host_key, name, value, path, expires_utc, is_secure FROM cookies "
            "WHERE host_key LIKE '%google.com' AND value != ''"
        ).fetchall()
        conn.close()
    finally:
        tmp_db.unlink(missing_ok=True)

    if not rows:
        raise ValueError("Nessun cookie Google trovato nel profilo Chrome (potrebbero essere cifrati).")

    # Costruisci la cookie string per la richiesta
    cookie_header = "; ".join(f"{name}={value}" for _, name, value, _, _, _ in rows)

    req = urllib.request.Request(csv_url, headers={
        "Cookie": cookie_header,
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    })
    with urllib.request.urlopen(req, timeout=15) as resp:
        content = resp.read().decode("utf-8")

    logger.info(f"  📄 Sheet letto: {len(content)} caratteri")
    reader = csv.DictReader(_io.StringIO(content))
    return list(reader)


async def read_sheet_with_playwright(page, sheet_url: str, logger) -> list:
    """Wrapper async — delega a read_sheet_with_cookies (operazione sincrona)."""
    # chrome_profile_dir viene estratto dall'URL del profilo corrente
    # non disponibile qui, ma lo passiamo tramite la chiusura nel chiamante
    raise NotImplementedError("Usa read_sheet_with_cookies direttamente")


def filter_post_by_date(posts: list, date_str: str) -> Optional[dict]:
    """Cerca il post il cui campo 'date' contiene la data (formato flessibile)."""
    normalized = date_str.replace("/", "-").strip()
    for post in posts:
        d = post.get("date", "").replace("/", "-").strip()
        if normalized in d or d.startswith(normalized) or d.endswith(normalized):
            return post
    return None


async def main():
    parser = argparse.ArgumentParser(description="GBP Multi-Sede Scheduler")
    parser.add_argument("--client", default="default", help="Slug del cliente (es. miscusi)")
    parser.add_argument("--use-csv", default="", dest="use_csv",
                        help="Usa questo CSV già pronto per tutte le sedi (salta la generazione)")
    parser.add_argument("--from-sheet", default="", dest="sheet_url",
                        help="URL Google Sheet da cui leggere i post (richiede --date)")
    parser.add_argument("--date", default="",
                        help="Filtra post per data dal Google Sheet (es. '22/06/2026')")
    parser.add_argument("--image", default="",
                        help="Path immagine da usare (override colonna image del sheet)")
    parser.add_argument("--discover", action="store_true",
                        help="Auto-scopre le sedi dalla pagina GBP invece di leggere ristoranti.csv")
    parser.add_argument("--group", default="Miscusi GMB Account",
                        help="Nome del gruppo da selezionare nel dropdown GBP (default: 'Miscusi GMB Account')")
    parser.add_argument("--only", default="",
                        help="Testa solo la sede che contiene questa stringa (es. 'Bergamo')")
    parser.add_argument("--skip", default="", nargs="+",
                        help="Salta le sedi che contengono queste stringhe (es. --skip Centrale)")
    parser.add_argument("--wait", type=int, default=0,
                        help="Secondi di attesa per il login invece di INVIO")
    args = parser.parse_args()
    client_slug = args.client
    chrome_profile_dir = f"./profiles/{client_slug}"

    run_ts = datetime.utcnow().strftime("%Y%m%dT%H%M%S")
    logger = setup_logging(run_ts)

    # ── Modalità --from-sheet: legge post da Google Sheet ─────────────
    if args.sheet_url:
        if not args.date:
            logger.error("❌ --from-sheet richiede anche --date (es. --date '22/06/2026')")
            sys.exit(1)

        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=chrome_profile_dir,
                channel="chrome",
                headless=HEADLESS,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
                viewport={"width": 1280, "height": 900},
            )
            page = context.pages[0] if context.pages else await context.new_page()

            # Controlla login
            await page.goto("https://business.google.com", wait_until="domcontentloaded")
            await asyncio.sleep(2)
            if "accounts.google.com" in page.url or "signin" in page.url.lower():
                logger.warning("⚠️  NON SEI LOGGATO — accedi nel browser aperto.")
                wait_sec = args.wait if args.wait > 0 else 180
                logger.info(f"   Hai {wait_sec} secondi per fare il login...")
                for remaining in range(wait_sec, 0, -1):
                    print(f"\r   ⏳ {remaining}s...", end="", flush=True)
                    await asyncio.sleep(1)
                    try:
                        if "accounts.google.com" not in page.url and "signin" not in page.url.lower():
                            print()
                            logger.info("   ✅ Login rilevato, continuo.")
                            break
                    except Exception:
                        break
                print()

            # Leggi il Google Sheet tramite APIRequestContext (cookie browser autenticati)
            try:
                import re as _re, io as _io
                _match = _re.search(r'/d/([a-zA-Z0-9_-]+)', args.sheet_url)
                if not _match:
                    raise ValueError(f"URL Google Sheet non valido: {args.sheet_url}")
                _sheet_id = _match.group(1)
                _csv_url = f"https://docs.google.com/spreadsheets/d/{_sheet_id}/export?format=csv&gid=0"
                logger.info(f"  📄 Leggo Google Sheet: {_csv_url}")
                _resp = await context.request.get(_csv_url)
                _content = await _resp.text()
                if not _resp.ok:
                    raise ValueError(f"HTTP {_resp.status}: {_content[:200]}")
                logger.info(f"  📄 Sheet letto: {len(_content)} caratteri")

                # Il foglio ha una riga titolo extra prima degli header reali — skippiamo la prima
                _lines = _content.splitlines()
                # Trova la riga degli header reali (contiene "Data" o "Tema")
                _header_idx = 0
                for _i, _line in enumerate(_lines):
                    if "Data" in _line and "Tema" in _line:
                        _header_idx = _i
                        break
                _csv_clean = "\n".join(_lines[_header_idx:])
                _raw_posts = list(csv.DictReader(_io.StringIO(_csv_clean)))

                # Mappa colonne foglio → formato publish_post
                _tipo_map = {"aggiornamenti": "update", "offerte": "offer"}
                posts = []
                for _r in _raw_posts:
                    _tipo = _tipo_map.get(_r.get("Tipologia di post", "").lower().strip(), "update")
                    posts.append({
                        "title":       _r.get("Tema", "").strip(),
                        "description": _r.get("Testo", "").strip(),
                        "date":        _r.get("Data", "").strip(),
                        "image":       _r.get("Immagine", "").strip(),
                        "cta_url":     "https://miscusi.com",
                        "cta_type":    "Book",
                        "post_type":   _tipo,
                    })
            except Exception as e:
                logger.error(f"❌ Errore lettura Google Sheet: {e}")
                await context.close()
                sys.exit(1)

            post = filter_post_by_date(posts, args.date)
            if not post:
                logger.error(f"❌ Nessun post trovato per la data '{args.date}' nel Google Sheet.")
                logger.error(f"   Date disponibili: {[p.get('date','') for p in posts]}")
                await context.close()
                sys.exit(1)

            logger.info(f"  ✅ Post trovato: {post.get('title', post.get('description',''))[:60]}")

            # Override immagine se specificata da CLI
            if args.image:
                post["image"] = args.image

            # Scopri sedi
            if args.discover:
                ristoranti = await discover_sedi_from_page(page, logger, group=args.group)
            else:
                if not Path(RISTORANTI_CSV).exists():
                    logger.error(f"❌ File non trovato: {RISTORANTI_CSV}. Usa --discover.")
                    await context.close()
                    sys.exit(1)
                with open(RISTORANTI_CSV, newline="", encoding="utf-8") as f:
                    ristoranti = list(csv.DictReader(f))

            # Filtri sedi
            if args.only:
                ristoranti = [r for r in ristoranti if args.only.lower() in r["nome"].lower()]
                logger.info(f"  🔍 --only '{args.only}': {len(ristoranti)} sedi")
            if args.skip:
                skip_list = args.skip if isinstance(args.skip, list) else [args.skip]
                ristoranti = [r for r in ristoranti if not any(s.lower() in r["nome"].lower() for s in skip_list)]
                logger.info(f"  🔍 --skip {skip_list}: {len(ristoranti)} sedi rimanenti")

            logger.info(f"\n{'═'*55}")
            logger.info(f"  🏪  Sedi da processare: {len(ristoranti)}")
            logger.info(f"{'═'*55}\n")

            # Scrivi CSV temporaneo con il singolo post per riutilizzare processa_sede()
            import tempfile
            import csv as csv_module
            tmp_csv = Path(tempfile.mktemp(suffix=".csv", dir="."))
            fieldnames = list(post.keys()) or ["title", "description", "date", "image", "cta_url", "cta_type", "post_type"]
            with open(tmp_csv, "w", newline="", encoding="utf-8") as f:
                writer = csv_module.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                writer.writerow(post)

            total_ok = total_fail = 0
            for r in ristoranti:
                nome = r["nome"]
                logger.info(f"\n{'─'*55}")
                logger.info(f"  📍  {nome}")
                logger.info(f"{'─'*55}")
                ok, fail = await processa_sede(page, r, str(tmp_csv), logger, run_ts, group=args.group)
                total_ok += ok
                total_fail += fail
                logger.info(f"  ✅ {ok} pubblicati  ❌ {fail} falliti")

            tmp_csv.unlink(missing_ok=True)

            # Salva lista sedi per uso futuro
            locations_file = Path("locations_miscusi.txt")
            with open(locations_file, "w", encoding="utf-8") as f:
                for r in ristoranti:
                    f.write(r["nome"] + "\n")
            logger.info(f"\n  📝 Lista sedi salvata in {locations_file}")

            logger.info(f"\n{'═'*55}")
            logger.info(f"  🏁  COMPLETATO")
            logger.info(f"  ✅  Totale pubblicati: {total_ok}")
            logger.info(f"  ❌  Totale falliti:    {total_fail}")
            logger.info(f"{'═'*55}\n")
            await context.close()
        return

    # ── Modalità --use-csv: salta la generazione ──────────────────────
    if args.use_csv:
        if not Path(args.use_csv).exists():
            logger.error(f"❌ CSV non trovato: {args.use_csv}")
            sys.exit(1)
        check_and_exit(args.use_csv)
        logger.info(f"  📄  Modalità --use-csv: {args.use_csv}")

        # Leggi location filter dal CSV (colonna 'location', vuota = tutte le sedi)
        with open(args.use_csv, newline="", encoding="utf-8") as f:
            csv_rows = list(csv.DictReader(f))
        location_filter = {r.get("location", "").strip() for r in csv_rows if r.get("location", "").strip()}

        async with async_playwright() as p:
            context = await p.chromium.launch_persistent_context(
                user_data_dir=chrome_profile_dir,
                channel="chrome",
                headless=HEADLESS,
                args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
                viewport={"width": 1280, "height": 900},
            )
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto("https://business.google.com", wait_until="domcontentloaded")
            await asyncio.sleep(2)

            if "accounts.google.com" in page.url or "signin" in page.url.lower():
                logger.warning("⚠️  NON SEI LOGGATO — accedi con 'Miscusi GMB Account' nel browser aperto.")
                wait_sec = args.wait if args.wait > 0 else 180
                logger.info(f"   Hai {wait_sec} secondi per fare il login...")
                for remaining in range(wait_sec, 0, -1):
                    print(f"\r   ⏳ {remaining}s...", end="", flush=True)
                    await asyncio.sleep(1)
                    # Controlla se l'utente ha già fatto login
                    try:
                        cur = page.url
                        if "accounts.google.com" not in cur and "signin" not in cur.lower():
                            print()
                            logger.info("   ✅ Login rilevato, continuo.")
                            break
                    except Exception:
                        break
                print()
                try:
                    await page.goto("https://business.google.com", wait_until="domcontentloaded")
                    await asyncio.sleep(2)
                except Exception as e:
                    logger.error(f"❌ Browser chiuso durante il login: {e}")
                    sys.exit(1)

            # Countdown iniziale
            if args.wait > 0:
                logger.info(f"ℹ️  Inizio tra {args.wait}s — assicurati di essere loggato nel browser...")
                for remaining in range(args.wait, 0, -1):
                    print(f"\r   ⏳ {remaining}s...", end="", flush=True)
                    await asyncio.sleep(1)
                print()

            # Scopri sedi
            if args.discover:
                ristoranti = await discover_sedi_from_page(page, logger, group=args.group)
            else:
                if not Path(RISTORANTI_CSV).exists():
                    logger.error(f"❌ File non trovato: {RISTORANTI_CSV}. Usa --discover per auto-scoprire le sedi.")
                    sys.exit(1)
                with open(RISTORANTI_CSV, newline="", encoding="utf-8") as f:
                    ristoranti = list(csv.DictReader(f))

            # Filtra per colonna location se presente nel CSV
            if location_filter:
                ristoranti = [r for r in ristoranti if r["nome"] in location_filter]
                logger.info(f"  🔍 Filtro location: {len(ristoranti)} sedi selezionate")

            # Filtra per --only (test su una sola sede)
            if args.only:
                ristoranti = [r for r in ristoranti if args.only.lower() in r["nome"].lower()]
                logger.info(f"  🔍 --only '{args.only}': {len(ristoranti)} sedi")

            # Escludi con --skip (accetta più valori)
            if args.skip:
                skip_list = args.skip if isinstance(args.skip, list) else [args.skip]
                ristoranti = [r for r in ristoranti if not any(s.lower() in r["nome"].lower() for s in skip_list)]
                logger.info(f"  🔍 --skip {skip_list}: {len(ristoranti)} sedi rimanenti")

            logger.info(f"\n{'═'*55}")
            logger.info(f"  🏪  Sedi da processare: {len(ristoranti)}")
            logger.info(f"{'═'*55}\n")

            total_ok = total_fail = 0
            for r in ristoranti:
                nome = r["nome"]
                logger.info(f"\n{'─'*55}")
                logger.info(f"  📍  {nome}")
                logger.info(f"{'─'*55}")
                ok, fail = await processa_sede(page, r, args.use_csv, logger, run_ts, group=args.group)
                total_ok += ok
                total_fail += fail
                logger.info(f"  ✅ {ok} pubblicati  ❌ {fail} falliti")

            logger.info(f"\n{'═'*55}")
            logger.info(f"  🏁  COMPLETATO")
            logger.info(f"  ✅  Totale pubblicati: {total_ok}")
            logger.info(f"  ❌  Totale falliti:    {total_fail}")
            logger.info(f"{'═'*55}\n")
            await context.close()
        return

    # ── Modalità standard: genera CSV + pubblica ──────────────────────
    if not Path(RISTORANTI_CSV).exists():
        logger.error(f"❌ File non trovato: {RISTORANTI_CSV}")
        sys.exit(1)

    with open(RISTORANTI_CSV, newline="", encoding="utf-8") as f:
        ristoranti = list(csv.DictReader(f))

    logger.info(f"\n{'═'*55}")
    logger.info(f"  🏪  Sedi trovate: {len(ristoranti)}")
    logger.info(f"  📅  Data inizio: {DATA_INIZIO}")
    logger.info(f"{'═'*55}\n")

    csv_files = {}
    for r in ristoranti:
        csv_file = genera_csv_per_sede(
            r["nome"], r["citta"], r["quartiere"],
            r["keywords"], r["cta_url"], DATA_INIZIO,
            logger,
        )
        if csv_file:
            check_and_exit(csv_file)
            csv_files[r["nome"]] = csv_file

    if not csv_files:
        logger.error("❌ Nessun CSV generato.")
        sys.exit(1)

    logger.info(f"\n✅ CSV generati per {len(csv_files)} sedi. Pronti per pubblicare.\n")

    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(
            user_data_dir=chrome_profile_dir,
            channel="chrome",
            headless=HEADLESS,
            args=["--disable-blink-features=AutomationControlled", "--no-sandbox"],
            viewport={"width": 1280, "height": 900},
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto("https://business.google.com", wait_until="domcontentloaded")
        await asyncio.sleep(2)

        if "accounts.google.com" in page.url or "signin" in page.url.lower():
            logger.warning("⚠️  Fai il login Google nel browser.")
            try:
                input("   Premi INVIO dopo aver fatto il login...")
            except EOFError:
                await asyncio.sleep(60)

        total_ok = total_fail = 0
        for r in ristoranti:
            nome = r["nome"]
            if nome not in csv_files:
                logger.info(f"\n⏭️  Salto {nome} (CSV non generato)")
                continue
            logger.info(f"\n{'─'*55}")
            logger.info(f"  📍  {nome} — {r.get('quartiere','')}, {r.get('citta','')}")
            logger.info(f"{'─'*55}")
            ok, fail = await processa_sede(page, r, csv_files[nome], logger, run_ts)
            total_ok += ok
            total_fail += fail
            logger.info(f"  ✅ {ok} pubblicati  ❌ {fail} falliti")

        logger.info(f"\n{'═'*55}")
        logger.info(f"  🏁  COMPLETATO")
        logger.info(f"  ✅  Totale pubblicati: {total_ok}")
        logger.info(f"  ❌  Totale falliti:    {total_fail}")
        logger.info(f"{'═'*55}\n")
        await context.close()


if __name__ == "__main__":
    asyncio.run(main())
