"""
SSN Sinensup - Actualizador Automático y Monitor de Balances
============================================================
Monitorea periódicamente el portal de la SSN (https://sinensup.ssn.gob.ar/Sinensup/),
detecta tanto nuevos períodos contables como republicaciones/rectificativas del período
vigente o de su comparativo interanual (comparación exacta por tamaño y CRC32 del .mdb),
extrae la base Access actualizada y ejecuta automáticamente el pipeline de cálculo y despliegue.

Uso:
  python ssn_updater.py                 # Ejecución inteligente (nuevos períodos + republicaciones)
  python ssn_updater.py --check         # Consulta períodos y verifica integridad CRC32 contra SSN
  python ssn_updater.py --force         # Fuerza la descarga y actualización del último período
  python ssn_updater.py --period 2026-3 # Descarga y procesa un período específico
"""

import os
import re
import sys
import glob
import zlib
import shutil
import zipfile
import tempfile
import argparse
import datetime
import subprocess
import requests
from bs4 import BeautifulSoup
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PORTAL_URL = "https://sinensup.ssn.gob.ar/Sinensup/menu.faces?idSession=reportes"
FRAME_CENTRAL_URL = "https://sinensup.ssn.gob.ar/Sinensup/sinesup_frame_central.html"
MENU2_URL = "https://sinensup.ssn.gob.ar/Sinensup/menu2.faces"
PERIOD_MDB_RE = re.compile(r"^(\d{4})-(\d+)\.mdb$", re.IGNORECASE)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def parse_period_tuple(period_str):
    """Convierte 'YYYY-Q' en una tupla (year, quarter) ordenable cronológicamente."""
    if not period_str:
        return (0, 0)
    match = re.match(r"^\s*(\d{4})-(\d+)\s*$", str(period_str))
    if not match:
        return (0, 0)
    return (int(match.group(1)), int(match.group(2)))


def compute_file_crc32(path):
    """Calcula el CRC-32 IEEE sin signo de un archivo para comparar contra ZipInfo.CRC."""
    crc = 0
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1048576), b""):
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def get_local_mdb_signature(period):
    """Retorna (exists, size_bytes, crc32) del archivo <period>.mdb local."""
    mdb_path = os.path.join(BASE_DIR, f"{period}.mdb")
    if not os.path.exists(mdb_path):
        return (False, 0, 0)
    size = os.path.getsize(mdb_path)
    crc = compute_file_crc32(mdb_path)
    return (True, size, crc)


def notify_system(title, message, is_error=False):
    """Muestra una notificación nativa en macOS (osascript) o Windows (Toast PowerShell)."""
    try:
        if sys.platform == "darwin":
            safe_title = str(title).replace("\\", "\\\\").replace('"', '\\"')
            safe_msg = str(message).replace("\\", "\\\\").replace('"', '\\"')
            apple_script = f'display notification "{safe_msg}" with title "{safe_title}"'
            subprocess.run(["osascript", "-e", apple_script], capture_output=True, text=True)
        elif sys.platform == "win32":
            ps_title = str(title).replace('"', '`"').replace("$", "`$")
            ps_msg = str(message).replace('"', '`"').replace("$", "`$")
            ps_script = f"""
            [reflection.assembly]::loadwithpartialname('System.Windows.Forms') | Out-Null
            $notify = New-Object System.Windows.Forms.NotifyIcon
            $notify.Icon = [System.Drawing.SystemIcons]::Information
            $notify.BalloonTipTitle = "{ps_title}"
            $notify.BalloonTipText = "{ps_msg}"
            $notify.BalloonTipIcon = [System.Windows.Forms.ToolTipIcon]::{"Error" if is_error else "Info"}
            $notify.Visible = $True
            $notify.ShowBalloonTip(10000)
            Start-Sleep -Seconds 1
            $notify.Dispose()
            """
            subprocess.run(["powershell", "-Command", ps_script], capture_output=True, text=True)
        else:
            print(f"[Notificación {'ERROR' if is_error else 'INFO'}] {title}: {message}")
    except Exception as e:
        print(f"[Aviso] No se pudo emitir notificación del sistema: {e}")


notify_windows = notify_system


def get_current_local_period():
    """Identifica cuál es el período más reciente cargado localmente."""
    mdb_files = glob.glob(os.path.join(BASE_DIR, "*.mdb"))
    periods = []
    for f in mdb_files:
        fname = os.path.basename(f)
        match = PERIOD_MDB_RE.match(fname)
        if match:
            periods.append(f"{match.group(1)}-{match.group(2)}")
    if not periods:
        return "2026-2"
    periods.sort(key=parse_period_tuple)
    return periods[-1]


def get_expected_next_period():
    """
    Calcula el siguiente período esperado y evalúa si estamos dentro de la ventana
    de sondeo (a partir de los 40 días posteriores al cierre del trimestre).

    Codificación oficial de archivos ZIP en SINENSUP (año y trimestre calendario):
      - Cierre 31-12 (Q2 del ejercicio): sondeo desde 10-Feb -> Período (YYYY-1)-4
      - Cierre 31-03 (Q3 del ejercicio): sondeo desde 10-May -> Período YYYY-1
      - Cierre 30-06 (Q4 anual):         sondeo desde 10-Ago -> Período YYYY-2
      - Cierre 30-09 (Q1 del ejercicio): sondeo desde 10-Nov -> Período YYYY-3
    """
    today = datetime.date.today()
    current_year = today.year

    check_dates = [
        (datetime.date(current_year, 2, 10), f"{current_year - 1}-4", "Segundo Trimestre del Ejercicio (cierre 31-12)"),
        (datetime.date(current_year, 5, 10), f"{current_year}-1", "Tercer Trimestre del Ejercicio (cierre 31-03)"),
        (datetime.date(current_year, 8, 10), f"{current_year}-2", "Cierre de Ejercicio Anual (cierre 30-06)"),
        (datetime.date(current_year, 11, 10), f"{current_year}-3", "Primer Trimestre del Ejercicio (cierre 30-09)"),
    ]

    for date_start, period_code, desc in check_dates:
        date_end = date_start + datetime.timedelta(days=50)
        if date_start <= today <= date_end:
            days_since = (today - date_start).days + 40
            return {
                "in_window": True,
                "period": period_code,
                "description": desc,
                "days_since_close": days_since,
                "deadline_passed": days_since > 45,
            }

    return {
        "in_window": False,
        "period": None,
        "description": "Fuera de ventana de presentación",
        "days_since_close": 0,
        "deadline_passed": False,
    }


def connect_ssn_portal():
    """Inicia sesión en el portal SSN y navega hasta el formulario de descarga de balances."""
    s = requests.Session()
    s.headers.update(HEADERS)

    s.get(PORTAL_URL, verify=False, timeout=20)
    s.get(FRAME_CENTRAL_URL, verify=False, timeout=20)
    r_menu2 = s.get(MENU2_URL, verify=False, timeout=20)

    soup = BeautifulSoup(r_menu2.text, "html.parser")
    view_state_el = soup.find("input", {"name": "javax.faces.ViewState"})
    if not view_state_el:
        raise Exception("No se pudo obtener el ViewState de la sesión en el menú de la SSN.")

    view_state = view_state_el["value"]

    post_data = {
        "j_id6": "j_id6",
        "j_id6_SUBMIT": "1",
        "javax.faces.ViewState": view_state,
        "jscook_action": "j_id6_j_id19_menu:A]archivozipbalances",
    }
    r_zip_page = s.post(MENU2_URL, data=post_data, verify=False, timeout=20)
    soup2 = BeautifulSoup(r_zip_page.text, "html.parser")

    form_dl = soup2.find("form", {"id": "j_id33"}) or soup2.find_all("form")[-1]
    action = form_dl.get("action") or "/Sinensup/facelets/archivoZipBalances.faces"
    view_state_dl = soup2.find("input", {"name": "javax.faces.ViewState"})["value"]
    select_el = soup2.find("select")
    select_name = select_el.get("name") if select_el else "j_id33:periodo"

    available_periods = [opt.get("value") for opt in soup2.find_all("option") if opt.get("value")]

    return {
        "session": s,
        "action_url": f"https://sinensup.ssn.gob.ar{action}",
        "form_id": form_dl.get("id", "j_id33"),
        "view_state": view_state_dl,
        "select_name": select_name,
        "available_periods": available_periods,
    }


def download_period_zip_temp(target_period, portal_info=None):
    """
    Descarga el archivo ZIP de un período en un archivo temporal y lee los metadatos
    exactos (tamaño descomprimido, CRC32 y fecha) del miembro .mdb interno.
    """
    info = portal_info or connect_ssn_portal()
    s = info["session"]
    action_url = info["action_url"]
    form_id = info["form_id"]
    view_state = info["view_state"]
    select_name = info["select_name"]

    dl_data = {
        form_id: form_id,
        f"{form_id}_SUBMIT": "1",
        "javax.faces.ViewState": view_state,
        select_name: target_period,
        f"{form_id}:j_id39": "Descargar",
    }

    r_file = s.post(action_url, data=dl_data, verify=False, stream=True, timeout=60)
    if r_file.status_code != 200:
        raise Exception(f"Error HTTP {r_file.status_code} al solicitar el archivo ZIP de {target_period}.")

    fd, tmp_zip_path = tempfile.mkstemp(prefix=f"ssn_{target_period}_", suffix=".zip")
    os.close(fd)
    try:
        with open(tmp_zip_path, "wb") as f:
            for chunk in r_file.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)

        zip_size = os.path.getsize(tmp_zip_path)
        if zip_size < 1000 or not zipfile.is_zipfile(tmp_zip_path):
            raise Exception(f"El archivo recibido para {target_period} ({zip_size} bytes) no es un ZIP válido.")

        with zipfile.ZipFile(tmp_zip_path, "r") as zf:
            for zi in zf.infolist():
                if zi.filename.lower().endswith(".mdb"):
                    dt_str = "%04d-%02d-%02d %02d:%02d:%02d" % zi.date_time
                    return {
                        "period": target_period,
                        "zip_path": tmp_zip_path,
                        "zip_size": zip_size,
                        "mdb_member": zi.filename,
                        "mdb_size": zi.file_size,
                        "mdb_crc": zi.CRC & 0xFFFFFFFF,
                        "mdb_datetime": dt_str,
                    }
        raise Exception(f"El archivo ZIP de {target_period} no contiene ningún archivo .mdb.")
    except Exception:
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass
        raise


def extract_zip_meta_to_local(zip_meta):
    """Extrae el .mdb desde el ZIP temporal ya descargado hacia BASE_DIR/<period>.mdb e invalida caché."""
    target_period = zip_meta["period"]
    tmp_zip_path = zip_meta["zip_path"]
    target_mdb_path = os.path.join(BASE_DIR, f"{target_period}.mdb")

    try:
        with tempfile.TemporaryDirectory(prefix="ssn_extract_") as tmp_dir:
            with zipfile.ZipFile(tmp_zip_path, "r") as zip_ref:
                extracted_raw = zip_ref.extract(zip_meta["mdb_member"], tmp_dir)
                if not os.path.exists(extracted_raw) or os.path.getsize(extracted_raw) < 1000:
                    raise Exception(f"No se pudo extraer un archivo .mdb válido para {target_period}.")
                shutil.copy2(extracted_raw, target_mdb_path)
        print(
            f"[SSN Crawler] Archivo .mdb actualizado: {target_mdb_path} "
            f"({os.path.getsize(target_mdb_path):,} bytes | fecha SSN: {zip_meta['mdb_datetime']})"
        )
    finally:
        if os.path.exists(tmp_zip_path):
            try:
                os.remove(tmp_zip_path)
            except OSError:
                pass

    cache_parquet = os.path.join(BASE_DIR, "balance_cache.parquet")
    if os.path.exists(cache_parquet):
        try:
            os.remove(cache_parquet)
        except OSError as e:
            print(f"[Aviso] No se pudo invalidar balance_cache.parquet: {e}")

    return target_mdb_path


def download_and_extract_period(portal_info, target_period):
    """Descarga el archivo ZIP del período y extrae el archivo .mdb en el directorio base."""
    print(f"[SSN Crawler] Iniciando descarga del período {target_period} desde la SSN...")
    # Usar sesión fresca para evitar colisión de javax.faces.ViewState entre múltiples descargas
    meta = download_period_zip_temp(target_period, portal_info=None)
    return extract_zip_meta_to_local(meta)


def check_period_sync_status(period, portal_info=None):
    """
    Compara el archivo <period>.mdb local contra el ZIP publicado actualmente en la SSN.
    Retorna dict con 'needs_update', metadatos locales y remotos, y 'zip_meta' temporal.
    """
    loc_exists, loc_size, loc_crc = get_local_mdb_signature(period)
    meta = download_period_zip_temp(period, portal_info=portal_info)
    needs_update = (not loc_exists) or (loc_size != meta["mdb_size"]) or (loc_crc != meta["mdb_crc"])
    return {
        "period": period,
        "needs_update": needs_update,
        "local_exists": loc_exists,
        "local_size": loc_size,
        "local_crc": loc_crc,
        "remote_size": meta["mdb_size"],
        "remote_crc": meta["mdb_crc"],
        "remote_datetime": meta["mdb_datetime"],
        "zip_meta": meta,
    }


def cleanup_sync_status(status_obj):
    """Elimina el archivo ZIP temporal asociado a un resultado de check_period_sync_status."""
    if not status_obj:
        return
    meta = status_obj.get("zip_meta") or {}
    zp = meta.get("zip_path")
    if zp and os.path.exists(zp):
        try:
            os.remove(zp)
        except OSError:
            pass


def run_update_pipeline():
    """Ejecuta en secuencia build_data.py, generate_html.py y deploy_to_github.py."""
    print("\n=======================================================")
    print(" EJECUTANDO PIPELINE COMPLETO DE PROCESAMIENTO Y DESPLIEGUE")
    print("=======================================================\n")

    steps = [
        ("1. Procesamiento de balances y consolidación de grupos", "build_data.py"),
        ("2. Generación del tablero interactivo index.html", "generate_html.py"),
        ("3. Despliegue automático a GitHub Pages", "deploy_to_github.py"),
    ]

    for desc, script_name in steps:
        script_path = os.path.join(BASE_DIR, script_name)
        print(f"\n>> {desc} ({script_name})...")
        res = subprocess.run([sys.executable, script_path], cwd=BASE_DIR, capture_output=False)
        if res.returncode != 0:
            raise Exception(f"El paso '{script_name}' falló con código de salida {res.returncode}.")

    print("\n=======================================================")
    print(" ACTUALIZACIÓN Y DESPLIEGUE FINALIZADOS CON ÉXITO")
    print("=======================================================\n")


def main():
    parser = argparse.ArgumentParser(description="Monitor y Actualizador Automático de Balances SSN")
    parser.add_argument("--check", action="store_true", help="Consultar períodos y verificar republicaciones CRC32 en SSN")
    parser.add_argument("--force", action="store_true", help="Forzar la descarga y reprocesamiento del último período")
    parser.add_argument("--period", type=str, help="Descargar y procesar un período específico (ej: 2026-3)")
    args = parser.parse_args()

    local_current = get_current_local_period()
    cal_info = get_expected_next_period()

    print("=======================================================")
    print(" SSN SINENSUP - ACTUALIZADOR AUTOMÁTICO DE BALANCES")
    print(f" Fecha actual: {datetime.date.today()}")
    print(f" Último período procesado localmente: {local_current}")
    print(f" Estado de calendario: {cal_info['description']}")
    print("=======================================================")

    try:
        portal_info = connect_ssn_portal()
        available = portal_info["available_periods"]
        latest_on_web = available[0] if available else None
        print(f"[SSN Portal] Períodos disponibles en la web: {', '.join(available[:6])}...")

        # Modo --check: verifica tanto períodos nuevos como republicaciones del período vigente y comparativo
        if args.check:
            print(f"\n[Resultado Check] Último período publicado en SSN: {latest_on_web}")
            if latest_on_web:
                st_main = check_period_sync_status(latest_on_web, portal_info=portal_info)
                try:
                    if st_main["needs_update"]:
                        print(
                            f"  -> [ACTUALIZACIÓN DISPONIBLE] {latest_on_web}: "
                            f"local={st_main['local_size']:,} B (CRC {st_main['local_crc']:08x}) vs "
                            f"SSN={st_main['remote_size']:,} B (CRC {st_main['remote_crc']:08x}, fecha {st_main['remote_datetime']})"
                        )
                    else:
                        print(
                            f"  -> [100% SINCRONIZADO] {latest_on_web}: "
                            f"{st_main['local_size']:,} B (CRC {st_main['local_crc']:08x}, fecha SSN {st_main['remote_datetime']})"
                        )
                finally:
                    cleanup_sync_status(st_main)

                yr, qtr = parse_period_tuple(latest_on_web)
                comp_per = f"{yr - 1}-{qtr}" if yr > 0 else None
                if comp_per and comp_per in available:
                    st_comp = check_period_sync_status(comp_per, portal_info=None)
                    try:
                        if st_comp["needs_update"]:
                            print(
                                f"  -> [ACTUALIZACIÓN COMPARATIVO] {comp_per}: "
                                f"local={st_comp['local_size']:,} B vs SSN={st_comp['remote_size']:,} B (fecha {st_comp['remote_datetime']})"
                            )
                        else:
                            print(
                                f"  -> [100% SINCRONIZADO] Comparativo {comp_per}: "
                                f"{st_comp['local_size']:,} B (CRC {st_comp['local_crc']:08x})"
                            )
                    finally:
                        cleanup_sync_status(st_comp)
            return

        # Modo explícito (--period o --force)
        if args.period or args.force:
            target = args.period or latest_on_web
            print(f"\n>> Procesando período objetivo (modo forzado/explícito): {target}...")
            download_and_extract_period(portal_info, target)

            target_yr, target_qtr = parse_period_tuple(target)
            if target_yr > 0:
                comp_period = f"{target_yr - 1}-{target_qtr}"
                if comp_period in available:
                    st_comp = check_period_sync_status(comp_period, portal_info=None)
                    if st_comp["needs_update"]:
                        print(f"\n>> Sincronizando período comparativo interanual: {comp_period}...")
                        extract_zip_meta_to_local(st_comp["zip_meta"])
                    else:
                        cleanup_sync_status(st_comp)

            run_update_pipeline()
            msg = f"El balance SSN del período {target} fue descargado y publicado exitosamente en el tablero."
            notify_system("SINENSUP Actualizado con Éxito", msg, is_error=False)
            return

        # Modo inteligente automático: detecta nuevos trimestres Y republicaciones CRC32 del período vigente / comparativo
        if not latest_on_web:
            raise Exception("El portal SSN no devolvió períodos disponibles.")

        updated_periods = []

        if parse_period_tuple(latest_on_web) > parse_period_tuple(local_current):
            print(f"[¡Nuevo trimestre detectado!] La SSN publicó el período '{latest_on_web}' (Local: '{local_current}').")
            st_latest = check_period_sync_status(latest_on_web, portal_info=portal_info)
            extract_zip_meta_to_local(st_latest["zip_meta"])
            updated_periods.append(latest_on_web)
        else:
            print(f"[Verificando integridad CRC32] Comprobando si la SSN republicó novedades en '{latest_on_web}'...")
            st_latest = check_period_sync_status(latest_on_web, portal_info=portal_info)
            if st_latest["needs_update"]:
                print(
                    f"[¡Republicación detectada en '{latest_on_web}'!] "
                    f"Local: {st_latest['local_size']:,} B -> SSN: {st_latest['remote_size']:,} B "
                    f"(fecha SSN: {st_latest['remote_datetime']})."
                )
                extract_zip_meta_to_local(st_latest["zip_meta"])
                updated_periods.append(latest_on_web)
            else:
                cleanup_sync_status(st_latest)
                print(
                    f"[OK] '{latest_on_web}' coincide 100% byte a byte con la SSN "
                    f"({st_latest['local_size']:,} B, CRC {st_latest['local_crc']:08x})."
                )

        # Verificar también el período comparativo interanual del último período vigente
        latest_yr, latest_qtr = parse_period_tuple(latest_on_web)
        if latest_yr > 0:
            comp_period = f"{latest_yr - 1}-{latest_qtr}"
            if comp_period in available:
                st_comp = check_period_sync_status(comp_period, portal_info=None)
                if st_comp["needs_update"]:
                    print(
                        f"[¡Actualización detectada en comparativo '{comp_period}'!] "
                        f"Local: {st_comp['local_size']:,} B -> SSN: {st_comp['remote_size']:,} B."
                    )
                    extract_zip_meta_to_local(st_comp["zip_meta"])
                    updated_periods.append(comp_period)
                else:
                    cleanup_sync_status(st_comp)

        if not updated_periods:
            if cal_info["in_window"] and cal_info["period"] and parse_period_tuple(cal_info["period"]) > parse_period_tuple(latest_on_web):
                print(
                    f"[En espera] Estamos en ventana de sondeo ({cal_info['days_since_close']} días post-cierre), "
                    f"pero el nuevo período '{cal_info['period']}' aún no fue subido por la SSN."
                )
            else:
                print("[Al día] El sistema está 100% sincronizado con la última versión publicada por la SSN.")
            return

        run_update_pipeline()
        msg = f"Balances SSN sincronizados ({', '.join(updated_periods)}) y tablero publicado exitosamente."
        notify_system("SINENSUP Actualizado con Éxito", msg, is_error=False)

    except Exception as e:
        err_msg = str(e)
        print(f"\n[ERROR] {err_msg}")

        if cal_info.get("deadline_passed", False) or args.force:
            alerta = (
                "Atención: Venció el plazo de presentación del balance SSN y la descarga automática tuvo un inconveniente. "
                "Por favor descarga el archivo ZIP manualmente desde https://sinensup.ssn.gob.ar/"
            )
            print(f"\n[ALERTA AL USUARIO] {alerta}")
            notify_system("Alerta SINENSUP - Descarga Manual Requerida", alerta, is_error=True)


if __name__ == "__main__":
    main()
