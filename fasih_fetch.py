#!/usr/bin/env python3
"""
fasih_fetch.py - mengambil data assignment FASIH (BPS) lewat API aplikasi,
menggunakan SESI / TOKEN MILIK PENGGUNA SENDIRI (bukan menyamar sebagai browser).

Alur pemakaian:
  1) Diagnosa dulu  : python fasih_fetch.py diagnose 3703bf49-49e4-49a3-a78d-8f8a42c1ae63
  2) Baru ambil data: python fasih_fetch.py fetch --ids ids.txt --out data/

Kredensial diambil dari environment variable. JANGAN ditulis di dalam file ini
dan jangan di-commit ke git:

  export FASIH_TOKEN='eyJhbGciOi...'        # dipakai sebagai: Authorization: Bearer <token>
  # atau, kalau aplikasinya memang berbasis cookie session:
  export FASIH_COOKIE='NAMA_COOKIE=nilai; NAMA_LAIN=nilai'

  export FASIH_CONTACT='nama.anda@bps.go.id'   # dicantumkan di User-Agent (opsional tapi disarankan)
"""

import argparse
import json
import os
import random
import sys
import time
from pathlib import Path

import requests

BASE = "https://fasih-sm.bps.go.id"
ENDPOINT = "/app/api/assignment-general/api/assignment/get-by-assignment-id"

# User-Agent yang JUJUR: mengidentifikasi skrip + kontak, bukan menyamar jadi Chrome.
CONTACT = os.environ.get("FASIH_CONTACT", "unset")
UA = f"fasih-data-pull/1.0 (BPS internal; kontak: {CONTACT}) python-requests"

TIMEOUT = 30
MAX_RETRY = 4


def build_session() -> requests.Session:
    token = os.environ.get("FASIH_TOKEN")
    cookie = os.environ.get("FASIH_COOKIE")
    if not token and not cookie:
        sys.exit(
            "ERROR: belum ada kredensial.\n"
            "  Set FASIH_TOKEN (Bearer) atau FASIH_COOKIE lebih dulu.\n"
            "  Cara ambil: buka FASIH di browser, login seperti biasa, DevTools > Network,\n"
            "  klik salah satu request ke /app/api/..., lihat Request Headers."
        )

    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        "Referer": f"{BASE}/app/",
    })
    if token:
        s.headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    if cookie:
        s.headers["Cookie"] = cookie
    return s


def classify(resp: requests.Response) -> str:
    """Terjemahkan respons jadi penyebab yang sebenarnya."""
    ct = (resp.headers.get("content-type") or "").lower()
    body = resp.text[:400].lower()

    if resp.status_code == 200 and "json" in ct:
        return "OK - data JSON diterima."
    if resp.status_code == 200 and "html" in ct:
        return ("DIALIHKAN KE HALAMAN LOGIN. Status 200 tapi isinya HTML, bukan JSON. "
                "Artinya kredensial tidak terkirim / sudah kedaluwarsa, BUKAN deteksi bot.")
    if resp.status_code == 401:
        return ("401 UNAUTHORIZED. Token tidak ada, salah, atau sudah expired. "
                f"WWW-Authenticate: {resp.headers.get('www-authenticate', '-')}")
    if resp.status_code == 403:
        if any(k in body for k in ("captcha", "cloudflare", "access denied", "incapsula", "blocked")):
            return ("403 dari WAF/pelindung bot di depan aplikasi. Ini kontrol milik BPS - "
                    "jangan dicoba dibypass; minta whitelist/akses API resmi ke pengelola FASIH.")
        return ("403 FORBIDDEN dari aplikasi. Kredensial valid tapi akun Anda tidak punya hak "
                "atas assignment ini, atau endpoint butuh role tertentu.")
    if resp.status_code == 404:
        return "404 - assignmentId tidak ditemukan atau path endpoint berubah."
    if resp.status_code == 429:
        return f"429 RATE LIMIT. Retry-After: {resp.headers.get('retry-after', '-')} detik. Turunkan kecepatan."
    if 500 <= resp.status_code < 600:
        return f"{resp.status_code} - error di sisi server. Coba lagi nanti dengan backoff."
    return f"{resp.status_code} - belum terklasifikasi."


def get_assignment(session: requests.Session, assignment_id: str, delay: float):
    """Satu request, dengan retry + backoff yang sopan. Return (resp, error_str)."""
    url = BASE + ENDPOINT
    for attempt in range(1, MAX_RETRY + 1):
        try:
            resp = session.get(url, params={"assignmentId": assignment_id}, timeout=TIMEOUT)
        except requests.RequestException as e:
            if attempt == MAX_RETRY:
                return None, f"gagal koneksi: {e}"
            time.sleep(delay * (2 ** attempt))
            continue

        # Hormati rate limit server, jangan dilawan.
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            if attempt == MAX_RETRY:
                return resp, classify(resp)
            wait = float(resp.headers.get("retry-after") or delay * (2 ** attempt))
            print(f"    -> {resp.status_code}, tunggu {wait:.0f}s (percobaan {attempt}/{MAX_RETRY})", flush=True)
            time.sleep(wait)
            continue

        return resp, None
    return None, "kehabisan percobaan"


def cmd_diagnose(args):
    session = build_session()
    url = BASE + ENDPOINT
    print(f"GET {url}?assignmentId={args.assignment_id}")
    print(f"UA : {UA}")
    print(f"Auth: {'Bearer token' if os.environ.get('FASIH_TOKEN') else 'Cookie'}\n")

    resp = session.get(url, params={"assignmentId": args.assignment_id}, timeout=TIMEOUT)

    print(f"STATUS        : {resp.status_code}")
    for h in ("content-type", "server", "www-authenticate", "retry-after",
              "x-ratelimit-remaining", "cf-ray", "x-cdn", "set-cookie"):
        if h in resp.headers:
            val = resp.headers[h]
            if h == "set-cookie":
                val = val.split("=")[0] + "=<disembunyikan>"
            print(f"{h:<14}: {val}")
    print(f"PANJANG BODY  : {len(resp.content)} bytes")
    print(f"\nCUPLIKAN BODY :\n{resp.text[:500]}\n")
    print("DIAGNOSA      :", classify(resp))


def cmd_fetch(args):
    session = build_session()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    log_path = out / "_log.jsonl"

    if args.ids:
        ids = [l.strip() for l in Path(args.ids).read_text().splitlines()
               if l.strip() and not l.startswith("#")]
    else:
        ids = [args.assignment_id]

    print(f"{len(ids)} assignmentId, jeda {args.delay}s, output -> {out}/\n")
    ok = skip = fail = 0

    with log_path.open("a", encoding="utf-8") as log:
        for i, aid in enumerate(ids, 1):
            target = out / f"{aid}.json"
            if target.exists() and not args.force:
                skip += 1
                continue

            print(f"[{i}/{len(ids)}] {aid}", flush=True)
            resp, err = get_assignment(session, aid, args.delay)

            if resp is None:
                fail += 1
                log.write(json.dumps({"id": aid, "ok": False, "error": err}) + "\n")
                print(f"    GAGAL: {err}")
            elif resp.status_code == 200 and "json" in (resp.headers.get("content-type") or ""):
                target.write_text(resp.text, encoding="utf-8")
                ok += 1
                log.write(json.dumps({"id": aid, "ok": True, "bytes": len(resp.content)}) + "\n")
            else:
                fail += 1
                diag = classify(resp)
                log.write(json.dumps({"id": aid, "ok": False, "status": resp.status_code,
                                      "diagnosa": diag}) + "\n")
                print(f"    GAGAL: {diag}")
                if resp.status_code in (401, 403):
                    print("\nBerhenti: kredensial ditolak. Ambil token baru lalu jalankan lagi "
                          "(file yang sudah ada akan dilewati).")
                    break
            log.flush()

            # jeda + jitter supaya tidak membebani server
            time.sleep(args.delay + random.uniform(0, args.delay * 0.3))

    print(f"\nSelesai. berhasil={ok} dilewati={skip} gagal={fail}. Log: {log_path}")


def main():
    p = argparse.ArgumentParser(description="Ambil data assignment FASIH dengan sesi Anda sendiri.")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("diagnose", help="cek satu request dan jelaskan penyebab kegagalan")
    d.add_argument("assignment_id")
    d.set_defaults(func=cmd_diagnose)

    f = sub.add_parser("fetch", help="ambil data dan simpan ke folder")
    f.add_argument("--ids", help="file berisi daftar assignmentId, satu per baris")
    f.add_argument("--assignment-id", help="satu assignmentId saja")
    f.add_argument("--out", default="data", help="folder output (default: data)")
    f.add_argument("--delay", type=float, default=2.0, help="jeda antar request, detik (default: 2)")
    f.add_argument("--force", action="store_true", help="timpa file yang sudah ada")
    f.set_defaults(func=cmd_fetch)

    args = p.parse_args()
    if args.cmd == "fetch" and not args.ids and not args.assignment_id:
        p.error("butuh --ids atau --assignment-id")
    args.func(args)


if __name__ == "__main__":
    main()
