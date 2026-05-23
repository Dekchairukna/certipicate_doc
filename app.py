import os
import re
import sqlite3
import subprocess
import shutil
import argparse
from datetime import datetime
from pathlib import Path

from flask import Flask, render_template, request, redirect, url_for, flash, send_from_directory
from werkzeug.utils import secure_filename

try:
    import fitz  # PyMuPDF ใช้อ่านข้อความใน PDF ที่ไม่ใช่สแกน
except Exception:
    fitz = None

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
INSTANCE_DIR = BASE_DIR / "instance"
DB_PATH = INSTANCE_DIR / "documents.db"
ALLOWED_EXTENSIONS = {"pdf", "png", "jpg", "jpeg", "tif", "tiff", "webp"}

app = Flask(__name__)
app.secret_key = "change-this-secret-key"
app.config["UPLOAD_FOLDER"] = str(UPLOAD_DIR)
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024

UPLOAD_DIR.mkdir(exist_ok=True)
INSTANCE_DIR.mkdir(exist_ok=True)


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(conn, table, col, ddl):
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db():
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT,
            doc_number TEXT,
            doc_date TEXT,
            category TEXT,
            organization TEXT,
            owner_name TEXT,
            owner_role TEXT,
            summary TEXT,
            tags TEXT,
            filename TEXT NOT NULL,
            original_filename TEXT,
            extracted_text TEXT,
            ocr_status TEXT,
            upload_mode TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    for col, ddl in [
        ("ocr_status", "ocr_status TEXT"),
        ("owner_name", "owner_name TEXT"),
        ("owner_role", "owner_role TEXT"),
        ("upload_mode", "upload_mode TEXT"),
    ]:
        ensure_column(conn, "documents", col, ddl)

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS document_pages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            document_id INTEGER NOT NULL,
            page_no INTEGER NOT NULL,
            filename TEXT NOT NULL,
            original_filename TEXT,
            extracted_text TEXT,
            ocr_status TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY(document_id) REFERENCES documents(id) ON DELETE CASCADE
        )
        """
    )
    conn.commit()
    conn.close()


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def run_command(cmd, timeout=40):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def extract_text_from_pdf(path):
    if fitz is not None:
        try:
            parts = []
            doc = fitz.open(str(path))
            for i, page in enumerate(doc, start=1):
                parts.append(f"\n--- หน้า {i} ---\n" + page.get_text())
            doc.close()
            text = "\n".join(parts).strip()
            if len(text) > 20:
                return text, "อ่าน PDF แบบข้อความสำเร็จ"
        except Exception:
            pass
    if shutil.which("pdftotext"):
        code, out, err = run_command(["pdftotext", str(path), "-"], timeout=50)
        if code == 0 and out.strip():
            return out.strip(), "อ่าน PDF ด้วย pdftotext สำเร็จ"
    return "", "PDF นี้น่าจะเป็นสแกนภาพ ให้แยกเป็นรูป JPG/PNG ก่อน หรือใช้ PDF ที่มีข้อความจริง"


def extract_text_from_image(path):
    tesseract = shutil.which("tesseract")
    if not tesseract:
        return "", "ยังไม่ได้ติดตั้ง Tesseract OCR ในเครื่อง Mac จึงอ่านข้อความจากภาพไม่ได้"
    for lang in ["tha+eng", "eng"]:
        code, out, err = run_command([tesseract, str(path), "stdout", "-l", lang, "--psm", "6"], timeout=60)
        if code == 0 and out.strip():
            return out.strip(), f"OCR สำเร็จด้วย Tesseract ภาษา {lang}"
    return "", "Tesseract ทำงานแล้ว แต่ยังอ่านข้อความไม่ออก ภาพอาจเอียง/ไม่ชัด/ไฟล์ไม่รองรับ"


def extract_text(path):
    suffix = Path(path).suffix.lower()
    if suffix == ".pdf":
        return extract_text_from_pdf(path)
    return extract_text_from_image(path)


def normalize_text(text):
    return re.sub(r"[ \t]+", " ", text or "").strip()


def guess_category(text, filename=""):
    s = f"{text} {filename}".lower()
    if "คำสั่ง" in s or "order" in s:
        return "คำสั่ง"
    if "เกียรติบัตร" in s or "certificate" in s or "certifies" in s:
        return "เกียรติบัตร"
    if "เชิญ" in s:
        return "หนังสือเชิญ"
    if "ผลงาน" in s or "portfolio" in s:
        return "ผลงาน"
    if "หนังสือ" in s or "เรื่อง" in s:
        return "หนังสือราชการ"
    return "เอกสารทั่วไป"


def guess_doc_number(text):
    text = normalize_text(text)
    patterns = [
        r"(?:คำสั่ง|ประกาศ|หนังสือ)?\s*(?:ที่|เลขที่)\s*([ก-๙A-Za-z0-9./\- ]{1,45}\d+\s*/\s*\d{2,4})",
        r"(?:No\.|NO\.|เลขที่)\s*([A-Za-z0-9./\-]+)",
        r"(\d+\s*/\s*\d{2,4})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return re.sub(r"\s+", "", m.group(1)).strip()
    return ""


def guess_date(text):
    text = normalize_text(text)
    months = "มกราคม|กุมภาพันธ์|มีนาคม|เมษายน|พฤษภาคม|มิถุนายน|กรกฎาคม|สิงหาคม|กันยายน|ตุลาคม|พฤศจิกายน|ธันวาคม"
    m = re.search(rf"(\d{{1,2}})\s*({months})\s*(\d{{4}})", text)
    if m:
        return f"{m.group(1)} {m.group(2)} {m.group(3)}"
    m = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", text)
    if m:
        return m.group(0)
    return ""


def guess_organization(text):
    for line in (text or "").splitlines()[:20]:
        line = line.strip()
        if any(w in line for w in ["โรงเรียน", "สำนักงาน", "สมาคม", "มหาวิทยาลัย", "วิทยาลัย", "อบจ.", "เทศบาล"]):
            return line[:180]
    return ""


def guess_title(text, original_filename):
    m = re.search(r"เรื่อง\s+(.+)", text or "")
    if m:
        return re.sub(r"\s+", " ", m.group(1).strip())[:180]
    lines = [re.sub(r"\s+", " ", x.strip()) for x in (text or "").splitlines() if x.strip()]
    for line in lines:
        if 8 <= len(line) <= 180 and not re.match(r"^(ที่|เลขที่|วันที่|---)", line):
            return line[:180]
    return Path(original_filename or "เอกสาร").stem


def make_tags(text, category, owner_name="", owner_role=""):
    keys = []
    for kw in ["กีฬา", "เปตอง", "อบรม", "แข่งขัน", "คณะกรรมการ", "ครู", "นักเรียน", "วิทยากร", "ผู้ฝึกสอน", "กรรมการ", "วิทยฐานะ", "เกียรติบัตร", "คำสั่ง"]:
        if kw in (text or ""):
            keys.append(kw)
    if owner_name:
        keys.insert(0, owner_name)
    if owner_role:
        keys.insert(1, owner_role)
    if category and category not in keys:
        keys.insert(0, category)
    return ", ".join(dict.fromkeys(keys[:12]))


def summarize(text):
    clean = re.sub(r"\s+", " ", text or "").strip()
    return clean[:500]


def owner_name_variants(owner_name):
    """สร้างรูปแบบชื่อที่ใช้ค้นหา เช่น นายพศิน พิมพ์คำไหล -> นายพศิน, พศิน, พิมพ์คำไหล"""
    name = (owner_name or "").strip()
    if not name:
        return []
    compact = re.sub(r"\s+", "", name)
    variants = [compact]
    parts = [x for x in re.split(r"\s+", name) if x]
    if parts:
        variants.append(re.sub(r"\s+", "", parts[0]))
        variants.append(re.sub(r"^(นาย|นาง|นางสาว|เด็กชาย|เด็กหญิง|ดร\.|ครู)", "", parts[0]))
    if len(parts) >= 2:
        variants.append(re.sub(r"\s+", "", "".join(parts[:2])))
        variants.append(re.sub(r"\s+", "", parts[-1]))
    # ตัดค่าว่างและค่าซ้ำ โดยเรียงจากยาวไปสั้นเพื่อให้จับชื่อเต็มก่อน
    variants = [v for v in dict.fromkeys(variants) if v and len(v) >= 2]
    return sorted(variants, key=len, reverse=True)


def find_owner_context(text, owner_name, window=90):
    """คืนข้อความใกล้ชื่อเจ้าของงาน เพื่อให้ผู้ใช้ตรวจดูและแก้หน้าที่เองได้"""
    if not text or not owner_name:
        return ""
    compact_text = re.sub(r"\s+", "", text)
    for v in owner_name_variants(owner_name):
        idx = compact_text.find(v)
        if idx >= 0:
            start = max(0, idx - window)
            end = min(len(compact_text), idx + len(v) + window)
            return compact_text[start:end]
    # ถ้าค้นในข้อความยุบช่องว่างไม่เจอ ลองค้นทีละบรรทัดแบบธรรมดา
    for line in text.splitlines():
        if any(v in re.sub(r"\s+", "", line) for v in owner_name_variants(owner_name)):
            return line.strip()
    return ""


def guess_owner_role(text, owner_name):
    """หา 'หน้าที่' จากคำใกล้ชื่อ แต่ไม่เอาคำหลอก เช่น เพื่อน ม.1/3 มาเป็นหน้าที่"""
    if not owner_name or not text:
        return ""

    variants = owner_name_variants(owner_name)
    compact_text = re.sub(r"\s+", "", text)
    if not variants or not any(v in compact_text for v in variants):
        return "ไม่พบชื่อนี้ในเอกสาร"

    roles = [
        "ครูผู้ฝึกสอน", "ผู้ฝึกสอน", "ผู้ควบคุมทีม", "ผู้จัดการทีม", "ผู้ช่วยผู้ฝึกสอน",
        "คณะกรรมการ", "กรรมการดำเนินงาน", "กรรมการ", "คณะทำงาน", "เจ้าหน้าที่",
        "วิทยากร", "ผู้ช่วยวิทยากร", "ผู้เข้าร่วม", "ผู้เข้าอบรม", "ผู้รับผิดชอบ",
        "ครูที่ปรึกษา", "เลขานุการ", "เหรัญญิก", "ประธาน", "รองประธาน", "นักกีฬา",
    ]
    bad_words = ["เพื่อน", "ห้อง", "ม.1", "ม1", "ม.2", "ม2", "ม.3", "ม3", "ป.1", "ป1", "ชั้น"]

    # ดูเป็นบรรทัดก่อน แม่นกว่า
    for line in text.splitlines():
        line_clean = line.strip()
        compact_line = re.sub(r"\s+", "", line_clean)
        if any(v in compact_line for v in variants):
            for role in roles:
                if role in line_clean:
                    return role
            m = re.search(r"(?:หน้าที่|ตำแหน่ง)\s*[:：]?\s*([ก-๙A-Za-z0-9 /._-]{2,60})", line_clean)
            if m:
                value = m.group(1).strip()
                if not any(b in value for b in bad_words):
                    return value

    context = find_owner_context(text, owner_name, window=120)
    for role in roles:
        if role in context:
            return role
    return "พบชื่อในเอกสาร แต่ยังเดาหน้าที่ไม่ได้ โปรดกดแก้ไขเพื่อระบุเอง"


def save_uploaded_file(file):
    original = file.filename
    safe = secure_filename(original) or "upload"
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    filename = f"{timestamp}_{safe}"
    filepath = UPLOAD_DIR / filename
    file.save(filepath)
    return filename, original, filepath


def analyze_text(text, original_name, form):
    owner_name = (form.get("owner_name") or "").strip()
    owner_role = (form.get("owner_role") or "").strip() or guess_owner_role(text, owner_name)
    category = form.get("category") or guess_category(text, original_name)
    return {
        "title": form.get("title") or guess_title(text, original_name),
        "doc_number": form.get("doc_number") or guess_doc_number(text),
        "doc_date": form.get("doc_date") or guess_date(text),
        "category": category,
        "organization": form.get("organization") or guess_organization(text),
        "owner_name": owner_name,
        "owner_role": owner_role,
        "tags": form.get("tags") or make_tags(text, category, owner_name, owner_role),
        "summary": form.get("summary") or summarize(text),
    }


@app.route("/")
def index():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    conn = get_db()
    sql = "SELECT * FROM documents WHERE 1=1"
    params = []
    if q:
        sql += " AND (title LIKE ? OR doc_number LIKE ? OR tags LIKE ? OR summary LIKE ? OR extracted_text LIKE ? OR owner_name LIKE ? OR owner_role LIKE ?)"
        like = f"%{q}%"
        params += [like, like, like, like, like, like, like]
    if category:
        sql += " AND category = ?"
        params.append(category)
    sql += " ORDER BY created_at DESC, id DESC"
    docs = conn.execute(sql, params).fetchall()
    stats = conn.execute("SELECT category, COUNT(*) AS total FROM documents GROUP BY category").fetchall()
    total = conn.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
    conn.close()
    return render_template("index.html", docs=docs, stats=stats, total=total, q=q, category=category)


@app.route("/upload", methods=["GET", "POST"])
def upload():
    if request.method == "POST":
        files = [f for f in request.files.getlist("files") if f and f.filename]
        files = [f for f in files if allowed_file(f.filename)]
        if not files:
            flash("ยังไม่ได้เลือกไฟล์ หรือไฟล์ไม่รองรับ", "warning")
            return redirect(url_for("upload"))

        auto_ocr = request.form.get("auto_ocr") == "on"
        upload_mode = request.form.get("upload_mode") or "separate"
        conn = get_db()

        if upload_mode == "one_document":
            page_rows = []
            full_text_parts = []
            statuses = []
            first_filename = ""
            first_original = files[0].filename
            for idx, file in enumerate(files, start=1):
                filename, original, filepath = save_uploaded_file(file)
                if idx == 1:
                    first_filename = filename
                text, status = ("", "ยังไม่ได้สั่ง OCR")
                if auto_ocr:
                    text, status = extract_text(filepath)
                full_text_parts.append(f"\n--- ไฟล์/หน้า {idx}: {original} ---\n{text}")
                statuses.append(f"หน้า {idx}: {status}")
                page_rows.append((idx, filename, original, text, status))

            full_text = "\n".join(full_text_parts).strip()
            data = analyze_text(full_text, first_original, request.form)
            cur = conn.execute(
                """
                INSERT INTO documents
                (title, doc_number, doc_date, category, organization, owner_name, owner_role, summary, tags, filename, original_filename, extracted_text, ocr_status, upload_mode, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (data["title"], data["doc_number"], data["doc_date"], data["category"], data["organization"], data["owner_name"], data["owner_role"], data["summary"], data["tags"], first_filename, first_original, full_text, " | ".join(statuses), "one_document", datetime.now().isoformat(timespec="seconds")),
            )
            doc_id = cur.lastrowid
            for page_no, filename, original, text, status in page_rows:
                conn.execute(
                    """INSERT INTO document_pages (document_id, page_no, filename, original_filename, extracted_text, ocr_status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (doc_id, page_no, filename, original, text, status, datetime.now().isoformat(timespec="seconds")),
                )
            conn.commit()
            conn.close()
            flash(f"อัปโหลดเป็นเอกสารเดียว {len(files)} หน้าเรียบร้อย", "success")
            return redirect(url_for("detail", doc_id=doc_id))

        saved = 0
        for file in files:
            filename, original, filepath = save_uploaded_file(file)
            text, ocr_status = ("", "ยังไม่ได้สั่ง OCR")
            if auto_ocr:
                text, ocr_status = extract_text(filepath)
            data = analyze_text(text, original, request.form)
            conn.execute(
                """
                INSERT INTO documents
                (title, doc_number, doc_date, category, organization, owner_name, owner_role, summary, tags, filename, original_filename, extracted_text, ocr_status, upload_mode, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (data["title"], data["doc_number"], data["doc_date"], data["category"], data["organization"], data["owner_name"], data["owner_role"], data["summary"], data["tags"], filename, original, text, ocr_status, "separate", datetime.now().isoformat(timespec="seconds")),
            )
            saved += 1
        conn.commit()
        conn.close()
        flash(f"อัปโหลดสำเร็จ {saved} ไฟล์", "success")
        return redirect(url_for("index"))
    return render_template("upload.html", tesseract_ok=bool(shutil.which("tesseract")), fitz_ok=fitz is not None)


@app.route("/document/<int:doc_id>")
def detail(doc_id):
    conn = get_db()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    pages = conn.execute("SELECT * FROM document_pages WHERE document_id = ? ORDER BY page_no", (doc_id,)).fetchall()
    conn.close()
    if not doc:
        flash("ไม่พบเอกสาร", "warning")
        return redirect(url_for("index"))
    owner_context = find_owner_context(doc["extracted_text"] or "", doc["owner_name"] or "")
    return render_template("detail.html", doc=doc, pages=pages, owner_context=owner_context)


@app.route("/document/<int:doc_id>/ocr", methods=["POST"])
def rerun_ocr(doc_id):
    conn = get_db()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    pages = conn.execute("SELECT * FROM document_pages WHERE document_id = ? ORDER BY page_no", (doc_id,)).fetchall()
    if not doc:
        conn.close()
        flash("ไม่พบเอกสาร", "warning")
        return redirect(url_for("index"))

    if pages:
        parts = []
        statuses = []
        for p in pages:
            text, status = extract_text(UPLOAD_DIR / p["filename"])
            parts.append(f"\n--- ไฟล์/หน้า {p['page_no']}: {p['original_filename']} ---\n{text}")
            statuses.append(f"หน้า {p['page_no']}: {status}")
            conn.execute("UPDATE document_pages SET extracted_text=?, ocr_status=? WHERE id=?", (text, status, p["id"]))
        text = "\n".join(parts).strip()
        ocr_status = " | ".join(statuses)
    else:
        text, ocr_status = extract_text(UPLOAD_DIR / doc["filename"])

    owner_name = doc["owner_name"] or ""
    owner_role = doc["owner_role"] or guess_owner_role(text, owner_name)
    title = doc["title"] or guess_title(text, doc["original_filename"])
    category = doc["category"] or guess_category(text, doc["original_filename"])
    doc_number = doc["doc_number"] or guess_doc_number(text)
    doc_date = doc["doc_date"] or guess_date(text)
    organization = doc["organization"] or guess_organization(text)
    tags = doc["tags"] or make_tags(text, category, owner_name, owner_role)
    summary = doc["summary"] or summarize(text)
    conn.execute(
        """
        UPDATE documents SET title=?, doc_number=?, doc_date=?, category=?, organization=?, owner_role=?, summary=?, tags=?, extracted_text=?, ocr_status=? WHERE id=?
        """,
        (title, doc_number, doc_date, category, organization, owner_role, summary, tags, text, ocr_status, doc_id),
    )
    conn.commit()
    conn.close()
    flash(ocr_status, "info")
    return redirect(url_for("detail", doc_id=doc_id))


@app.route("/document/<int:doc_id>/edit", methods=["GET", "POST"])
def edit(doc_id):
    conn = get_db()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    if not doc:
        conn.close()
        flash("ไม่พบเอกสาร", "warning")
        return redirect(url_for("index"))
    if request.method == "POST":
        owner_name = request.form.get("owner_name", "").strip()
        owner_role = request.form.get("owner_role", "").strip()
        extracted_text = request.form.get("extracted_text", doc["extracted_text"] or "")
        conn.execute(
            """
            UPDATE documents
            SET title=?, doc_number=?, doc_date=?, category=?, organization=?, owner_name=?, owner_role=?, summary=?, tags=?, extracted_text=?
            WHERE id=?
            """,
            (request.form.get("title", ""), request.form.get("doc_number", ""), request.form.get("doc_date", ""), request.form.get("category", ""), request.form.get("organization", ""), owner_name, owner_role, request.form.get("summary", ""), request.form.get("tags", ""), extracted_text, doc_id),
        )
        conn.commit()
        conn.close()
        flash("แก้ไขข้อมูลเรียบร้อย", "success")
        return redirect(url_for("detail", doc_id=doc_id))
    conn.close()
    return render_template("edit.html", doc=doc)


@app.route("/document/<int:doc_id>/delete", methods=["POST"])
def delete(doc_id):
    conn = get_db()
    doc = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
    pages = conn.execute("SELECT * FROM document_pages WHERE document_id = ?", (doc_id,)).fetchall()
    if doc:
        for p in pages:
            (UPLOAD_DIR / p["filename"]).unlink(missing_ok=True)
        (UPLOAD_DIR / doc["filename"]).unlink(missing_ok=True)
        conn.execute("DELETE FROM document_pages WHERE document_id = ?", (doc_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
        conn.commit()
        flash("ลบเอกสารแล้ว", "success")
    conn.close()
    return redirect(url_for("index"))


@app.route("/uploads/<path:filename>")
def uploaded_file(filename):
    return send_from_directory(app.config["UPLOAD_FOLDER"], filename)


@app.route("/init-db")
def init_db_route():
    init_db()
    flash("สร้าง/อัปเดตฐานข้อมูลเรียบร้อย", "success")
    return redirect(url_for("index"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", 5002)))
    args = parser.parse_args()
    init_db()
    app.run(debug=True, host="0.0.0.0", port=args.port)
