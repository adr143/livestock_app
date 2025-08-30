import os
import re
import json
import pandas as pd
from datetime import datetime, timedelta
from dotenv import load_dotenv
from openai import OpenAI
from flask import Flask, request, jsonify, render_template, send_from_directory

from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
    ListFlowable, ListItem
)
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib import colors

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

load_dotenv()

client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

CALENDAR_API = ["https://www.googleapis.com/auth/calendar"]

UPLOAD_FOLDER = "uploads"
OUTPUT_FOLDER = "outputs"

os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

app = Flask(__name__)
app.config["UPLOAD_FOLDER"] = UPLOAD_FOLDER
app.config["OUTPUT_FOLDER"] = OUTPUT_FOLDER

def get_calendar_service():
    creds = None
    if os.path.exists("token.json"):
        creds = Credentials.from_authorized_user_file("token.json", CALENDAR_API)
    if not creds or not creds.valid:
        flow = InstalledAppFlow.from_client_secrets_file("credentials.json", CALENDAR_API)
        creds = flow.run_local_server(port=0)
        with open("token.json", "w") as token:
            token.write(creds.to_json())
    return build("calendar", "v3", credentials=creds)

def push_to_calendar(json_file):
    results = []
    if not os.path.exists(json_file):
        return {"error": f"JSON file not found: {json_file}"}

    with open(json_file, "r") as f:
        data = json.load(f)

    service = get_calendar_service()
    for task in data.get("timetable", []):
        date_str = task.get("date")
        if not date_str or date_str.lower() == "tbd":
            continue

        try:
            start_date = datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            results.append({"skipped": date_str})
            continue

        event = {
            "summary": f"{task.get('animal', '')} - {task.get('task', '')}",
            "description": task.get("notes", ""),
            "start": {"date": start_date.strftime("%Y-%m-%d")},
            "end": {"date": (start_date + timedelta(days=1)).strftime("%Y-%m-%d")},
            "reminders": {
                "useDefault": False,
                "overrides": [
                    {"method": "popup", "minutes": 60},
                    {"method": "popup", "minutes": 24*60}
                ],
            },
        }
        created_event = service.events().insert(calendarId="primary", body=event).execute()
        results.append({"event": created_event.get("htmlLink")})
    return results

def process_csv(csv_path):
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    pdf_file = os.path.join(OUTPUT_FOLDER, f"Livestock_Timetable_{timestamp}.pdf")
    json_file = os.path.join(OUTPUT_FOLDER, f"Livestock_Timetable_{timestamp}.json")

    df = pd.read_csv(csv_path)
    csv_text = df.to_string(index=False)

    prompt = f"""
    You are an assistant that summarizes livestock farm records.

    Here are the records:
    {csv_text}

    I want you to do the following:
    1. Create a timetable of scheduled tasks (treatments, immunizations, follow-ups, etc.).
    2. Include reminders of future tasks.
    3. Use Markdown tables for structured data (| Date | Animal | Task | Notes |).
    4. Use bullet points (- like this) for reminders.
    5. Add short notes if needed.
    6. And lastly, output a JSON object with this exact structure:

    {{
      "timetable": [
        {{
          "date": "YYYY-MM-DD",
          "animal": "string",
          "task": "string",
          "notes": "string"
        }}
      ],
      "reminders": [
        "string",
        "string"
      ]
    }}
    """

    response = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content": prompt}],
        temperature=0
    )

    summary_text = response.choices[0].message.content.strip()

    summary_text = re.sub(r"```(?:json)?", "", summary_text).strip("` \n")

    json_match = re.search(r"\{.*?\}", summary_text, re.S)
    if json_match:
        json_text = json_match.group(0)
        try:
            data = json.loads(json_text)
            with open(json_file, "w") as f:
                json.dump(data, f, indent=2)
            # Remove only this JSON chunk from the text
            summary_text = summary_text.replace(json_text, "")
        except Exception as e:
            raise Exception(f"JSON parsing failed: {e}\nExtracted text:\n{json_text[:200]}...")
    else:
        raise Exception("No JSON found in AI response.")

    doc = SimpleDocTemplate(pdf_file, pagesize=A4)
    styles = getSampleStyleSheet()
    elements = []
    elements.append(Paragraph("Livestock Farm Timetable & Reminders", styles["Title"]))
    elements.append(Spacer(1, 12))

    tables = re.findall(r"(\|.*\|(?:\n\|.*\|)+)", summary_text)
    for i, t in enumerate(tables, start=1):
        table_text = t.strip().splitlines()
        table_data = [[c.strip() for c in row.split("|")[1:-1]] for row in table_text]
        col_count = len(table_data[0])
        tbl = Table(table_data, colWidths=[doc.width / col_count] * col_count)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#f0f0f0")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.black),
            ("ALIGN", (0,0), (-1,-1), "CENTER"),
            ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
            ("FONTSIZE", (0,0), (-1,-1), 9),
            ("GRID", (0,0), (-1,-1), 0.5, colors.grey),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.whitesmoke]),
        ]))
        elements.append(Paragraph(f"Table {i}: Scheduled Tasks", styles["Heading2"]))
        elements.append(tbl)
        elements.append(Spacer(1, 12))
        summary_text = summary_text.replace(t, "")

    bullets, lines_left = [], []
    for line in summary_text.split("\n"):
        if line.strip().startswith(("-", "*")):
            bullets.append(ListItem(Paragraph(line.strip()[1:].strip(), styles["Normal"])))
        elif line.strip():
            lines_left.append(line.strip())

    if bullets:
        elements.append(Paragraph("Future Reminders", styles["Heading2"]))
        elements.append(ListFlowable(bullets, bulletType="bullet"))
        elements.append(Spacer(1, 12))

    for line in lines_left:
        elements.append(Paragraph(line, styles["Normal"]))
        elements.append(Spacer(1, 6))

    doc.build(elements)

    return os.path.basename(pdf_file), os.path.basename(json_file), data

@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")

@app.route("/generate", methods=["POST"])
def generate():
    if "file" not in request.files:
        return jsonify({"error": "CSV file is required"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "No selected file"}), 400

    file_path = os.path.join(app.config["UPLOAD_FOLDER"], file.filename)
    file.save(file_path)

    try:
        pdf_file, json_file, data = process_csv(file_path)
        calendar_results = push_to_calendar(os.path.join(app.config["OUTPUT_FOLDER"], json_file))

        return render_template(
            "result.html",
            pdf_file=pdf_file,
            json_file=json_file,
            timetable=data.get("timetable", []),
            reminders=data.get("reminders", []),
            calendar_results=json.dumps(calendar_results, indent=2)
        )
    except Exception as e:
        return f"<p style='color:red'>Error: {str(e)}</p>"

@app.route("/download/<filename>")
def download(filename):
    return send_from_directory(app.config["OUTPUT_FOLDER"], filename, as_attachment=True)

if __name__ == "__main__":
    app.run(debug=True)
