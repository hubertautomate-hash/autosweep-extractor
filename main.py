from flask import Flask, request, send_file, jsonify, render_template
import pdfplumber, pandas as pd, re, io, os
from dateutil import parser as dateparser

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024

TAG_RE = re.compile(r"TagNumber\s*:\s*(\d+)", re.IGNORECASE)
PLATE_RE = re.compile(r"Plate\s*Number\s*:\s*([A-Z0-9\- ]+)", re.IGNORECASE)
IER_RE = re.compile(r"IER\s*No\.?\s*:\s*([0-9\-]+)", re.IGNORECASE)
TOTAL_USAGE_RE = re.compile(r"Total\s*Usage\s*:\s*(?:Php\s*)?([\d,]+\.\d{2})", re.IGNORECASE)
TRANS_RE = re.compile(r"^(?P<date>\d{1,2}/\d{1,2}/\d{4})\s+(?P<time>\d{1,2}:\d{2}:\d{2})\s+(?P<body>.+?)\s+(?P<amount>\d{1,3}(?:,\d{3})*\.\d{2})$")

def clean_amount(s):
    if s is None: return None
    s = str(s).replace("Php","").replace("PHP","").replace("₱","").replace("\xa0","").replace(",","").strip()
    try:
        return float(s)
    except:
        return None

def clean_plate(s):
    if not s: return ""
    s = str(s).upper()
    s = re.sub(r'[^A-Z0-9]', '', s)
    return s

def process_pdf_bytes(pdf_bytes, source_name="upload.pdf"):
    rows = []
    current_tag = ""
    current_plate = ""
    current_ier = ""
    current_total = None

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        total_pages = len(pdf.pages)
        print(f"Processing {total_pages} pages from {source_name}...")
        
        for page_num, page in enumerate(pdf.pages, 1):
            if page_num % 50 == 0:
                print(f"Processed {page_num}/{total_pages} pages...")
            
            text = page.extract_text(layout=False, x_tolerance=3, y_tolerance=3) or ""
            lines = text.split("\n")
            for raw in lines:
                line = raw.strip()
                if not line: continue

                m = TAG_RE.search(line)
                if m: current_tag = m.group(1).strip()

                m = PLATE_RE.search(line)
                if m: current_plate = clean_plate(m.group(1).strip())

                m = IER_RE.search(line)
                if m: current_ier = m.group(1).strip()

                m = TOTAL_USAGE_RE.search(line)
                if m:
                    current_total = clean_amount(m.group(1))
                    rows.append({
                        "SourceFile": source_name,
                        "RowType": "TOTAL_USAGE",
                        "TagNumber": current_tag,
                        "PlateNumber": current_plate,
                        "IER": current_ier,
                        "Date": None,
                        "Time": None,
                        "Description": "TOTAL USAGE",
                        "Amount": current_total
                    })
                    continue

                m = TRANS_RE.match(line)
                if m:
                    date_s = m.group("date")
                    time_s = m.group("time")
                    body = m.group("body").strip()
                    amount_s = m.group("amount")
                    try:
                        dt = dateparser.parse(f"{date_s} {time_s}")
                        date_iso = dt.date().isoformat()
                        time_iso = dt.time().isoformat()
                    except:
                        date_iso = date_s
                        time_iso = time_s
                    rows.append({
                        "SourceFile": source_name,
                        "RowType": "TRANSACTION",
                        "TagNumber": current_tag,
                        "PlateNumber": current_plate,
                        "IER": current_ier,
                        "Date": date_iso,
                        "Time": time_iso,
                        "Description": body,
                        "Amount": clean_amount(amount_s)
                    })
                    continue

                fallback = re.match(r"^(?P<date>\d{1,2}/\d{1,2}/\d{4})\s+(?P<time>\d{1,2}:\d{2})(?::\d{2})?\s+(?P<rest>.+)$", line)
                if fallback:
                    rest = fallback.group("rest").strip()
                    parts = rest.rsplit(" ", 1)
                    if len(parts) == 2 and re.match(r"^\d{1,3}(?:,\d{3})*\.\d{2}$", parts[1]):
                        amount_s = parts[1]; body = parts[0]
                        try:
                            dt = dateparser.parse(f"{fallback.group('date')} {fallback.group('time')}")
                            date_iso = dt.date().isoformat()
                            time_iso = dt.time().isoformat()
                        except:
                            date_iso = fallback.group('date'); time_iso = fallback.group('time')
                        rows.append({
                            "SourceFile": source_name,
                            "RowType": "TRANSACTION",
                            "TagNumber": current_tag,
                            "PlateNumber": current_plate,
                            "IER": current_ier,
                            "Date": date_iso,
                            "Time": time_iso,
                            "Description": body,
                            "Amount": clean_amount(amount_s)
                        })
                        continue
        
        print(f"Completed processing {total_pages} pages. Found {len(rows)} rows.")
    return rows

@app.route("/")
def index():
    return render_template("index.html")

@app.route("/extract", methods=["POST"])
def extract():
    MAX_FILE_SIZE = 200 * 1024 * 1024
    
    if "file" not in request.files:
        return jsonify({"error":"no file part"}), 400
    
    f = request.files["file"]
    if f.filename == "" or f.filename is None:
        return jsonify({"error":"no file selected"}), 400
    
    if not f.filename.lower().endswith('.pdf'):
        return jsonify({"error":"only PDF files are allowed"}), 400
    
    bytes_pdf = f.read()
    
    if len(bytes_pdf) == 0:
        return jsonify({"error":"uploaded file is empty"}), 400
    
    if len(bytes_pdf) > MAX_FILE_SIZE:
        return jsonify({"error":"file size exceeds 200MB limit"}), 400
    
    print(f"Starting extraction for {f.filename} ({len(bytes_pdf) / 1024 / 1024:.1f} MB)")
    
    if not bytes_pdf.startswith(b'%PDF'):
        return jsonify({"error":"invalid PDF file format"}), 400
    
    try:
        rows = process_pdf_bytes(bytes_pdf, source_name=f.filename)
    except Exception as e:
        return jsonify({"error": f"failed to parse PDF: {str(e)}"}), 422
    
    if not rows:
        return jsonify({"error":"no transaction data found in PDF"}), 400

    try:
        df = pd.DataFrame(rows)
        df["PlateLen"] = df["PlateNumber"].astype(str).str.len()
        df["Plate_6"] = df.apply(lambda r: r["PlateNumber"] if r["PlateLen"]==6 else None, axis=1)
        df["Plate_7"] = df.apply(lambda r: r["PlateNumber"] if r["PlateLen"]==7 else None, axis=1)

        out = io.BytesIO()
        with pd.ExcelWriter(out, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="DATA")
        out.seek(0)

        filename = os.path.splitext(f.filename)[0] + "_clean.xlsx"
        return send_file(out, download_name=filename, as_attachment=True, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        return jsonify({"error": f"failed to generate Excel file: {str(e)}"}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
