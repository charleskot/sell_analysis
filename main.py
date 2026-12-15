"""Entry point: CLI interface for the Real Estate Investment Analyzer."""
import logging
import os
import sys
from pathlib import Path

import typer
import yaml
from dotenv import load_dotenv
from rich.console import Console
from rich.table import Table
from rich import print as rprint

load_dotenv()

# Loud env dump at startup — hides secrets but confirms vars are present
def _dump_env():
    import os as _os
    tk = _os.environ.get("TELEGRAM_TOKEN", "")
    ck = _os.environ.get("TELEGRAM_CHAT_ID", "")
    tk_preview = f"{tk[:8]}...{tk[-4:]}" if tk else "(EMPTY)"
    print(f"[STARTUP] TELEGRAM_TOKEN = {tk_preview}", flush=True)
    print(f"[STARTUP] TELEGRAM_CHAT_ID = {ck or '(EMPTY)'}", flush=True)
    # Also list any env var starting with TELE
    tele_keys = [k for k in _os.environ if k.upper().startswith("TELE")]
    print(f"[STARTUP] All TELE* env vars: {tele_keys}", flush=True)

_dump_env()

app = typer.Typer(help="Analizador de Inversión Inmobiliaria España")
console = Console()


def load_config() -> dict:
    config_path = Path(__file__).parent / "config.yaml"
    with open(config_path) as f:
        return yaml.safe_load(f)


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("sell_analysis.log"),
        ],
    )


def init_db(config: dict) -> None:
    from models.db import init_engine, create_all_tables
    db_path = config["database"]["path"]
    if not Path(db_path).is_absolute():
        db_path = str(Path(__file__).parent / db_path)
    init_engine(db_path)
    create_all_tables()


@app.command()
def scrape(
    portal: str = typer.Option("all", help="Portal a scrapear: all, idealista, fotocasa, pisos, habitaclia"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logging detallado"),
):
    """Arranca el scheduler permanente (scrape cada 12h + digest + feedback poll)."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    if portal != "all":
        for p in config["portals"]:
            if p != portal:
                config["portals"][p]["enabled"] = False

    from scheduler.jobs import PipelineOrchestrator, create_scheduler

    console.print("[cyan]Iniciando scheduler...[/cyan]")
    scheduler, orchestrator = create_scheduler(config)

    console.print("[cyan]Ejecutando primera pasada...[/cyan]")
    try:
        stats = orchestrator.run_purchase_scrape()
        console.print(f"[green]Primera pasada:[/green] {stats}")
    except Exception as e:
        console.print(f"[red]Error en primera pasada:[/red] {e}")

    print("[STARTUP] Running one-shot feedback poll before scheduler loop", flush=True)
    try:
        orchestrator.run_feedback_poll()
        print("[STARTUP] Feedback poll ok", flush=True)
    except Exception as e:
        print(f"[STARTUP] Feedback poll error: {e}", flush=True)

    console.print(f"[green]Scheduler activo. Próximo scraping en {config['scheduler']['scrape_interval_hours']}h[/green]")
    print("[STARTUP] Calling scheduler.start() — entering main loop", flush=True)
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        console.print("[yellow]Scheduler detenido.[/yellow]")
    except Exception as e:
        print(f"[FATAL] scheduler.start() crashed: {e!r}", flush=True)
        import traceback
        traceback.print_exc()
        raise


@app.command("mail-auth")
def mail_auth(
    port: int = typer.Option(8765, help="Puerto local para el redirect de Google"),
):
    """Autoriza el acceso de solo lectura al Gmail de alertas (una sola vez)."""
    from ingest.gmail_oauth import GmailAuthError, run_auth_flow, save_refresh_token

    config = load_config()

    console.print("[cyan]Autorización de Gmail (permiso de solo lectura)[/cyan]")
    console.print("Se abrirá el navegador. Elige la cuenta del buzón de alertas.\n")

    try:
        refresh_token, email = run_auth_flow(config, port=port)
    except GmailAuthError as e:
        console.print(f"[red]Error:[/red] {e}")
        raise typer.Exit(code=1)

    path = save_refresh_token(config, refresh_token, email)
    console.print(f"\n[green]✅ Autorizado:[/green] {email or '(cuenta desconocida)'}")
    console.print(f"[green]Token guardado en:[/green] {path}")
    console.print("\nComprueba la conexión con: [cyan]python main.py mail-check[/cyan]")


@app.command("mail-check")
def mail_check(verbose: bool = typer.Option(False, "--verbose", "-v")):
    """Verifica el acceso al buzón sin procesar nada."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    backend = (config.get("email_ingest", {}) or {}).get("backend", "gmail_api")
    if backend == "imap":
        from ingest.mailbox import Mailbox
        reader = Mailbox(config)
    else:
        from ingest.gmail_api import GmailReader
        reader = GmailReader(config)

    ok, message = reader.check_connection()
    if ok:
        console.print(f"[green]✅ Conexión correcta[/green] — {message}")
    else:
        console.print(f"[red]❌ Fallo:[/red] {message}")
        raise typer.Exit(code=1)


@app.command("mail-once")
def mail_once(verbose: bool = typer.Option(False, "--verbose", "-v")):
    """Lee las alertas nuevas del buzón una vez y sale (para pruebas)."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    from scheduler.jobs import PipelineOrchestrator

    console.print("[cyan]Leyendo correo de alertas...[/cyan]")
    orchestrator = PipelineOrchestrator(config)
    stats = orchestrator.run_email_ingest()

    console.print(
        f"\n[green]Resultado:[/green] {stats['emails']} emails · "
        f"{stats['parsed']} anuncios · {stats['new']} nuevos · "
        f"{stats['alerts_sent']} alertas enviadas"
    )
    for portal, pstats in stats.get("by_portal", {}).items():
        console.print(f"  📧 {portal}: {pstats['parsed']} anuncios, {pstats['alerts']} alertas")


@app.command("mail-recheck")
def mail_recheck(
    days: int = typer.Option(7, help="Cuántos días atrás volver a leer"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
):
    """Relee el correo de los últimos días para reparar lo mal interpretado.

    A parser fix only helps the mail that arrives after it. When the fix
    recovers something the stored listings are missing — 265 of them had no
    city because the wrong segment of the email was read as the title — the
    mail is still in the mailbox and re-reading repairs them in place.

    Safe to run: an alert already sent is never sent again, so this corrects
    the record without repeating anything. Anything that only now matches,
    because the bot finally knows where it is, is sent once.
    """
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    import time as _time
    from models.db import get_telegram_state, set_telegram_state
    from ingest.gmail_api import STATE_KEY

    previous = get_telegram_state(STATE_KEY, "")
    rewound = int((_time.time() - days * 86400) * 1000)
    set_telegram_state(STATE_KEY, str(rewound))
    console.print(f"[cyan]Releyendo el correo de los últimos {days} días…[/cyan]")

    from scheduler.jobs import PipelineOrchestrator

    try:
        stats = PipelineOrchestrator(config).run_email_ingest()
    except Exception:
        # Leave the cursor where it was rather than silently re-reading
        # everything again on the next cycle.
        if previous:
            set_telegram_state(STATE_KEY, previous)
        raise

    console.print(
        f"[green]Releídos:[/green] {stats['emails']} correos · "
        f"{stats['parsed']} anuncios · {stats['new']} nuevos · "
        f"{stats['alerts_sent']} alertas"
    )


@app.command("db-dump")
def db_dump(
    path: str = typer.Option("state/db.sql", help="Fichero de salida"),
):
    """Vuelca la base de datos a SQL de texto (para versionarla en el repo).

    Texto y no el .db binario: los cambios se pueden revisar y git los
    almacena como diffs en vez de reescribir el fichero entero.
    """
    import sqlite3
    from pathlib import Path

    config = load_config()
    db_path = Path(config["database"]["path"])
    if not db_path.exists():
        console.print(f"[yellow]No hay base de datos en {db_path}, nada que volcar.[/yellow]")
        raise typer.Exit(code=0)

    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(db_path)
    try:
        with out.open("w", encoding="utf-8") as fh:
            for line in conn.iterdump():
                fh.write(f"{line}\n")
    finally:
        conn.close()

    console.print(f"[green]Volcado:[/green] {out} ({out.stat().st_size / 1024:.0f} KB)")


@app.command("db-restore")
def db_restore(
    path: str = typer.Option("state/db.sql", help="Fichero SQL de entrada"),
):
    """Reconstruye la base de datos desde el volcado de texto."""
    import sqlite3
    from pathlib import Path

    config = load_config()
    src = Path(path)
    if not src.exists():
        console.print(f"[yellow]No existe {src} — se empezará en frío.[/yellow]")
        raise typer.Exit(code=0)

    db_path = Path(config["database"]["path"])
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(src.read_text(encoding="utf-8"))
        conn.commit()
        n = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    finally:
        conn.close()

    console.print(f"[green]Restaurado:[/green] {n} anuncios desde {src}")


@app.command("browser-probe")
def browser_probe(verbose: bool = typer.Option(False, "--verbose", "-v")):
    """Leer las búsquedas del navegador y contar lo que sale. No escribe nada.

    Exists to answer one question before anything depends on it: does the
    portal answer the CI runner the way it answers a laptop? A datacenter
    address can be refused where a residential one is not, and nothing
    tested elsewhere proves otherwise.
    """
    setup_logging(verbose)
    config = load_config()
    cfg = (config.get("browser_scraping") or {}).get("habitaclia") or {}
    searches = cfg.get("searches") or []
    if not searches:
        console.print("[yellow]No hay búsquedas configuradas.[/yellow]")
        raise typer.Exit(1)

    from scraper.habitaclia_browser import scrape

    total, failed = 0, 0
    for s in searches:
        label = s.get("district") or s.get("city") or s["url"][-40:]
        try:
            found = scrape(s["url"], max_pages=cfg.get("max_pages", 3),
                           city=s.get("city"), district=s.get("district"))
        except Exception as e:
            failed += 1
            console.print(f"[red]✗ {label}: {type(e).__name__}: {str(e)[:120]}[/red]")
            continue
        full = sum(1 for x in found if x["price"] and x["area_m2"] and x["rooms"])
        total += len(found)
        console.print(f"✓ {label:<18} {len(found):>3} pisos · {full:>3} completos")
        for x in found[:2]:
            console.print(f"    {x['price']:>9,.0f}€  {x['area_m2'] or '?'}m²  "
                          f"{x['rooms'] or '?'}hab  {x['title'][:50]}")

    console.print(f"\nTotal: {total} pisos en {len(searches) - failed}/{len(searches)} búsquedas")
    if failed == len(searches):
        raise typer.Exit(1)


@app.command("tick")
def tick(verbose: bool = typer.Option(False, "--verbose", "-v")):
    """Un ciclo completo: lee alertas, avisa, y recoge tu feedback.

    Pensado para ejecución periódica sin proceso permanente (cron / GitHub
    Actions), donde el scheduler de APScheduler no tiene dónde vivir.
    """
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    from analysis import zone_cache
    from scheduler import heartbeat
    from scheduler.jobs import PipelineOrchestrator

    # Each zone's prices asked once per tick, not once per listing: the
    # per-listing queries made the tick outrun its 20 minutes and it was
    # killed before sending anything.
    zone_cache.enable()
    orchestrator = PipelineOrchestrator(config)

    # Answer the chat before doing anything slow or failure-prone. Reading
    # the mailbox used to come first and was not guarded, so a Gmail hiccup
    # ended the whole tick before the reply was ever sent: the user typed
    # into a bot that had already died that cycle, and every cycle after.
    try:
        orchestrator.run_feedback_poll()
    except Exception as e:
        console.print(f"[yellow]Feedback poll falló:[/yellow] {e}")

    # Before the mailbox, on purpose: reading the portal directly does not
    # depend on Gmail, and the mailbox has died twice for weeks at a time.
    # A dead token must not also take the portal down with it. Runs every
    # half hour; on the other ticks it returns at once.
    try:
        browser = orchestrator.run_browser_scrape()
        if browser.get("searches"):
            console.print(
                f"[green]Navegador:[/green] {browser['searches']} búsquedas · "
                f"{browser['parsed']} pisos · {browser['new']} nuevos · "
                f"{browser['alerts_sent']} alertas"
                + (f" · {browser['seeded']} sembradas" if browser["seeded"] else "")
            )
    except Exception as e:
        console.print(f"[yellow]Navegador falló:[/yellow] {e}")

    # Pisos.com, read directly: every quarter of an hour
    try:
        pisos = orchestrator.run_pisos_com()
        if pisos.get("searches"):
            console.print(
                f"[green]Pisos.com:[/green] {pisos['searches']} búsquedas · "
                f"{pisos['parsed']} pisos · {pisos['new']} nuevos · "
                f"{pisos['alerts_sent']} alertas"
                + (f" · {pisos['seeded']} sembradas" if pisos["seeded"] else "")
            )
    except Exception as e:
        console.print(f"[yellow]Pisos.com falló:[/yellow] {e}")

    # Servihabitat, read directly: every half hour
    try:
        svh = orchestrator.run_servihabitat()
        if svh.get("searches"):
            console.print(f"[green]Servihabitat:[/green] {svh['parsed']} pisos · "
                          f"{svh['new']} nuevos · {svh['alerts_sent']} alertas")
    except Exception as e:
        console.print(f"[yellow]Servihabitat falló:[/yellow] {e}")

    # Aliseda, read directly: every two hours
    try:
        ali = orchestrator.run_aliseda()
        if ali.get("searches"):
            console.print(f"[green]Aliseda:[/green] {ali['parsed']} pisos · "
                          f"{ali['new']} nuevos · {ali['alerts_sent']} alertas")
    except Exception as e:
        console.print(f"[yellow]Aliseda falló:[/yellow] {e}")

    # Idealista through Apify: its emails cannot be a feed. Every hour and a
    # half by day; on the other ticks it returns at once.
    try:
        ideal = orchestrator.run_idealista_apify()
        if ideal.get("runs"):
            console.print(
                f"[green]Idealista (Apify):[/green] {ideal['parsed']} pisos · "
                f"{ideal['new']} nuevos · {ideal['alerts_sent']} alertas"
                + (f" · {ideal['seeded']} sembrados" if ideal["seeded"] else "")
            )
    except Exception as e:
        console.print(f"[yellow]Idealista (Apify) falló:[/yellow] {e}")

    # Fotocasa the same way: its emails are as thin as Idealista's.
    try:
        foto = orchestrator.run_fotocasa_apify()
        if foto.get("runs"):
            console.print(
                f"[green]Fotocasa (Apify):[/green] {foto['parsed']} pisos · "
                f"{foto['new']} nuevos · {foto['alerts_sent']} alertas"
                + (f" · {foto['seeded']} sembrados" if foto["seeded"] else "")
            )
    except Exception as e:
        console.print(f"[yellow]Fotocasa (Apify) falló:[/yellow] {e}")

    # The agencies' Instagram posts: flats some of them never put on a portal
    try:
        insta = orchestrator.run_instagram_apify()
        if insta.get("runs"):
            console.print(
                f"[green]Instagram (Apify):[/green] {insta['parsed']} pisos · "
                f"{insta['new']} nuevos · {insta['alerts_sent']} alertas"
            )
    except Exception as e:
        console.print(f"[yellow]Instagram (Apify) falló:[/yellow] {e}")

    # And the hashtags, where agencies off the list and owners post too
    try:
        tags = orchestrator.run_instagram_hashtags()
        if tags.get("runs"):
            console.print(
                f"[green]Instagram #:[/green] {tags['parsed']} pisos · "
                f"{tags['new']} nuevos · {tags['alerts_sent']} alertas"
            )
    except Exception as e:
        console.print(f"[yellow]Instagram # falló:[/yellow] {e}")

    tg_cfg = config.get("alerts", {}).get("telegram", {})
    pulse_minutes = tg_cfg.get("pulse_minutes", 0)
    failure_minutes = tg_cfg.get("failure_notice_minutes", 60)

    try:
        stats = orchestrator.run_email_ingest()
    except Exception as e:
        console.print(f"[red]Lectura de correo falló:[/red] {e}")
        heartbeat.beat(cycle=os.environ.get("BOT_CYCLE", "?"), error=str(e)[:120])
        # Rate-limited like the healthy pulse: a mailbox that stays broken
        # must not turn into a message every three minutes.
        from scheduler.quiet_hours import is_quiet

        if not is_quiet(config) and heartbeat.failure_notice_due(failure_minutes):
            orchestrator.alerter.send_pulse(error=str(e)[:200])
            heartbeat.mark_failure_notice()
        raise typer.Exit(code=1)

    console.print(
        f"[green]Correo:[/green] {stats['emails']} emails · "
        f"{stats['parsed']} anuncios · {stats['new']} nuevos · "
        f"{stats['alerts_sent']} alertas"
    )
    for portal, pstats in stats.get("by_portal", {}).items():
        console.print(f"  📧 {portal}: {pstats['parsed']} anuncios, {pstats['alerts']} alertas")

    # Not rate-limited: each unreadable email is seen once, because the
    # mailbox cursor moves past it. Staying quiet here is what let a portal
    # go unparsed for days while looking like a portal with nothing to say.
    if stats.get("unreadable"):
        orchestrator.alerter.send_unreadable_warning(stats["unreadable"])

    # The portal truncating its own alert reads, from the chat, exactly like
    # the bot missing listings. The fix is on the portal, so it has to reach
    # the person who can make it.
    # Except where the portal is already read directly: Habitaclia's search
    # pages carry every flat its summary emails leave out, so telling the
    # user to split those alerts — which its app will not even let him
    # save — asks him to fix something that no longer needs fixing.
    truncated = stats.get("truncated") or []
    if ((config.get("browser_scraping") or {}).get("habitaclia") or {}).get("enabled"):
        truncated = [t for t in truncated if t[0] != "habitaclia"]
    if truncated:
        orchestrator.alerter.send_truncation_warning(truncated)

    # Anything suppressed overnight, or lost to an outage, goes out here.
    # The alert path only fires on freshly parsed email and that email is
    # never read twice, so without this sweep a listing found at three in
    # the morning would stay in the database unmentioned for ever.
    stats["alerts_sent"] += orchestrator.send_pending()

    # Flats on sale since before the bot looked, never sent: a few an hour
    try:
        stats["alerts_sent"] += orchestrator.send_backlog()
    except Exception as e:
        console.print(f"[yellow]Pisos ya en venta falló:[/yellow] {e}")

    # His 👍/👎 from the notifications: the taste judge learns from them
    try:
        orchestrator.poll_taste_feedback()
    except Exception as e:
        console.print(f"[yellow]Valoraciones falló:[/yellow] {e}")

    # No token may ever be saved in the state, which is committed publicly
    try:
        orchestrator.scrub_state_secrets()
    except Exception as e:
        console.print(f"[yellow]Limpieza de secretos falló:[/yellow] {e}")

    # Once: bank flats filed under a street instead of their town
    try:
        orchestrator.repair_bank_towns()
    except Exception as e:
        console.print(f"[yellow]Reparar pisos de banco falló:[/yellow] {e}")

    # The price of every flat he liked, read from its advert every few hours
    try:
        orchestrator.check_favourites()
    except Exception as e:
        console.print(f"[yellow]Favoritos falló:[/yellow] {e}")

    # The map page's data, every half hour
    try:
        n = orchestrator.export_map()
        if n >= 0:
            console.print(f"[green]Mapa:[/green] {n} pisos")
    except Exception as e:
        console.print(f"[yellow]Mapa falló:[/yellow] {e}")

    # Every morning, what became of yesterday's flats — so a miss is seen
    # the next day, not discovered by the user a week later.
    try:
        orchestrator.send_daily_control()
    except Exception as e:
        console.print(f"[yellow]Control diario falló:[/yellow] {e}")

    # The mailbox can also fail without any call failing: the portals simply
    # stop arriving, or an alert gets deleted. Forty-four hours passed that
    # way, every request returning 200, the bot reporting itself healthy and
    # not one listing reaching anyone.
    stale_after = tg_cfg.get("stale_mailbox_hours", 12)
    stale = heartbeat.mailbox_stale_for()
    if stale_after and stale and stale > stale_after:
        from scheduler.quiet_hours import is_quiet

        if not is_quiet(config) and heartbeat.failure_notice_due(failure_minutes):
            orchestrator.alerter.send_pulse(
                error=f"llevo {stale:.0f} horas sin recibir un solo anuncio. "
                      f"O los portales han dejado de enviar, o sus alertas se han caído."
            )
            heartbeat.mark_failure_notice()

    heartbeat.beat(
        cycle=os.environ.get("BOT_CYCLE", "?"),
        emails=stats["emails"], new=stats["new"], alerts=stats["alerts_sent"],
        errors=stats.get("errors", 0),
    )

    if heartbeat.pulse_due(pulse_minutes):
        orchestrator.alerter.send_pulse(stats)
        heartbeat.mark_pulse()


@app.command("scrape-once")
def scrape_once(
    portal: str = typer.Option("all", help="Portal a scrapear: all, idealista, fotocasa, pisos, habitaclia"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logging detallado"),
):
    """Ejecuta un solo scrape y sale (para pruebas)."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    if portal != "all":
        for p in config["portals"]:
            if p != portal:
                config["portals"][p]["enabled"] = False

    from scheduler.jobs import PipelineOrchestrator

    console.print("[cyan]Ejecutando scraper (modo único)...[/cyan]")
    orchestrator = PipelineOrchestrator(config)
    stats = orchestrator.run_purchase_scrape()
    console.print(f"[green]Completado:[/green] {stats}")


@app.command()
def dashboard():
    """Lanza el dashboard de Streamlit."""
    import subprocess
    dashboard_path = Path(__file__).parent / "dashboard" / "app.py"
    console.print("[cyan]Iniciando dashboard en http://localhost:8501[/cyan]")
    subprocess.run(["streamlit", "run", str(dashboard_path)], check=True)


@app.command()
def init_db_cmd():
    """Inicializa la base de datos."""
    config = load_config()
    init_db(config)
    console.print("[green]Base de datos inicializada correctamente.[/green]")


@app.command()
def scrape_rentals(
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Logging detallado"),
):
    """Scrapea alquileres y actualiza los precios medios de zona en la DB."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    from scheduler.jobs import PipelineOrchestrator

    orchestrator = PipelineOrchestrator(config)
    console.print("[cyan]Scrapeando alquileres...[/cyan]")
    stats = orchestrator.run_rental_scrape()
    console.print(
        f"[green]Completado:[/green] {stats['valid']} muestras, "
        f"{stats['zones_updated']} zonas actualizadas, {stats['skipped']} descartadas"
    )


@app.command()
def digest(
    if_due: bool = typer.Option(
        False, "--if-due",
        help="Enviar solo si hoy todavía no se ha enviado (para el bucle continuo)",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
):
    """Envía el resumen diario de top oportunidades por Telegram."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    from datetime import datetime, timezone
    from models.db import get_telegram_state, set_telegram_state
    from scheduler.jobs import digest_due

    now = datetime.now(timezone.utc)
    if if_due:
        if not digest_due(now, get_telegram_state("last_digest_date", "")):
            console.print("[dim]Resumen diario: aún no toca.[/dim]")
            return
        # Marked before sending, not after. Anything that goes wrong between
        # here and the last line used to leave the date unwritten, so the
        # next cycle three minutes later sent the digest again — which is
        # exactly what happened, twice in one morning.
        set_telegram_state("last_digest_date", now.strftime("%Y-%m-%d"))

    from scheduler.jobs import PipelineOrchestrator

    orchestrator = PipelineOrchestrator(config)
    if not orchestrator.alerter.enabled:
        console.print("[red]Telegram no configurado. Añade TELEGRAM_TOKEN y TELEGRAM_CHAT_ID al .env[/red]")
        return

    console.print("[cyan]Enviando resumen diario...[/cyan]")
    ok = orchestrator.run_daily_digest()
    if ok:
        console.print("[green]✓ Resumen enviado por Telegram[/green]")
    else:
        console.print("[yellow]Sin viviendas nuevas en 24h — no se envió nada[/yellow]")


@app.command()
def feedback(
    poll: bool = typer.Option(False, "--poll", help="Consultar Telegram y guardar clicks/respuestas nuevas"),
    verdict: str = typer.Option("yes", "--verdict", help="yes | no | maybe (para listar)"),
    verbose: bool = typer.Option(False, "--verbose", "-v"),
):
    """Muestra el feedback recibido y opcionalmente hace polling manual."""
    setup_logging(verbose)
    config = load_config()
    init_db(config)

    from alerts.telegram_bot import TelegramAlerter
    from models.db import get_feedback_summary, get_liked_listings

    if poll:
        alerter = TelegramAlerter(config)
        n = alerter.poll_feedback()
        console.print(f"[cyan]Poll completado: {n} eventos nuevos[/cyan]")

    summary = get_feedback_summary()
    console.print("\n[bold]Resumen de feedback:[/bold]")
    total = sum(summary.values()) or 0
    for v_key, label in [("yes", "👍 Me interesa"), ("maybe", "🤔 Ver luego"), ("no", "👎 No"), ("note", "💬 Notas")]:
        console.print(f"  {label}: {summary.get(v_key, 0)}")
    console.print(f"  [dim]total: {total}[/dim]\n")

    rows = get_liked_listings(verdict=verdict, limit=15)
    if rows:
        console.print(f"[bold]Últimas viviendas con verdict='{verdict}':[/bold]")
        for r in rows:
            price = r.get("price") or 0
            city = (r.get("city") or "").title()
            dist = (r.get("district") or "").title()
            loc = f"{dist}, {city}" if dist else city
            note = r.get("note") or ""
            note_str = f" — nota: {note[:60]}" if note else ""
            console.print(f"  • {loc:35s} {price:>10,.0f}€  {r.get('url', '')}{note_str}")


@app.command()
def export(
    output: str = typer.Option("listings_export.csv", help="Ruta del archivo CSV de salida"),
    min_score: float = typer.Option(0, help="Score mínimo para exportar"),
):
    """Exporta los anuncios con métricas a CSV."""
    import pandas as pd
    from sqlalchemy import select
    from models.schema import listings, investment_metrics

    config = load_config()
    init_db(config)

    from models.db import get_engine
    engine = get_engine()

    with engine.connect() as conn:
        query = (
            select(
                listings.c.id,
                listings.c.portal,
                listings.c.url,
                listings.c.price,
                listings.c.area_m2,
                listings.c.price_per_m2,
                listings.c.rooms,
                listings.c.condition,
                listings.c.city,
                listings.c.district,
                listings.c.first_seen_at,
                investment_metrics.c.gross_yield_pct,
                investment_metrics.c.net_yield_pct,
                investment_metrics.c.estimated_monthly_rent,
                investment_metrics.c.payback_years,
                investment_metrics.c.investment_score,
            )
            .join(investment_metrics, listings.c.id == investment_metrics.c.listing_id, isouter=True)
            .where(listings.c.is_active == True)
        )
        if min_score > 0:
            query = query.where(investment_metrics.c.investment_score >= min_score)

        rows = conn.execute(query.order_by(investment_metrics.c.investment_score.desc())).fetchall()

    if not rows:
        console.print("[yellow]No hay datos para exportar.[/yellow]")
        return

    df = pd.DataFrame(rows)
    df.to_csv(output, index=False)
    console.print(f"[green]Exportados {len(df)} anuncios a {output}[/green]")


@app.command()
def show_top(
    top: int = typer.Option(20, "--top", help="Número de mejores oportunidades a mostrar"),
    city: str = typer.Option("", "--city", help="Filtrar por ciudad"),
    min_yield: float = typer.Option(0, "--min-yield", help="Rentabilidad bruta mínima (%)"),
):
    """Muestra las mejores oportunidades de inversión en la terminal."""
    from sqlalchemy import select, and_
    from models.schema import listings, investment_metrics

    config = load_config()
    init_db(config)

    from models.db import get_engine
    engine = get_engine()

    with engine.connect() as conn:
        conditions = [listings.c.is_active == True]
        if city:
            conditions.append(listings.c.city == city.lower())
        if min_yield > 0:
            conditions.append(investment_metrics.c.gross_yield_pct >= min_yield)

        rows = conn.execute(
            select(
                listings.c.city,
                listings.c.district,
                listings.c.price,
                listings.c.area_m2,
                listings.c.rooms,
                listings.c.condition,
                investment_metrics.c.gross_yield_pct,
                investment_metrics.c.net_yield_pct,
                investment_metrics.c.estimated_monthly_rent,
                investment_metrics.c.payback_years,
                investment_metrics.c.investment_score,
                listings.c.url,
            )
            .join(investment_metrics, listings.c.id == investment_metrics.c.listing_id)
            .where(and_(*conditions))
            .order_by(investment_metrics.c.investment_score.desc())
            .limit(top)
        ).fetchall()

    if not rows:
        console.print("[yellow]No hay datos. Ejecuta primero: python main.py scrape --once[/yellow]")
        return

    table = Table(title=f"Top {top} Oportunidades de Inversión", show_lines=True)
    table.add_column("Score", style="bold green", width=6)
    table.add_column("Ciudad/Barrio", width=20)
    table.add_column("Precio", width=12)
    table.add_column("m²/Hab", width=8)
    table.add_column("Rent.Bruta", width=10)
    table.add_column("Rent.Neta", width=9)
    table.add_column("Alq/mes", width=9)
    table.add_column("Payback", width=8)
    table.add_column("Estado", width=12)

    for row in rows:
        city_str = f"{(row[0] or '').title()}"
        if row[1]:
            city_str += f"\n{row[1].title()}"
        score = row[10] or 0
        score_style = "green" if score >= 70 else "yellow" if score >= 50 else "red"

        table.add_row(
            f"[{score_style}]{score:.0f}[/{score_style}]",
            city_str,
            f"{(row[2] or 0):,.0f}€",
            f"{(row[3] or 0):.0f}m²/{row[4] or '?'}h",
            f"{(row[6] or 0):.1f}%",
            f"{(row[7] or 0):.1f}%",
            f"{(row[8] or 0):,.0f}€",
            f"{(row[9] or 0):.0f}a",
            row[5] or "—",
        )

    console.print(table)


if __name__ == "__main__":
    app()
