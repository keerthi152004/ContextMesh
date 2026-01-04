import os
import pickle
import base64
import json
import requests
import re
from dateparser.search import search_dates
from email.mime.text import MIMEText
from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request as GoogleRequest
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from openai import OpenAI
from datetime import datetime, timedelta

# -------------------- Flask Setup -------------------- #
app = Flask(__name__, static_folder='.', static_url_path='')
CORS(app, resources={r"/*": {"origins": "*"}}, supports_credentials=True)

# -------------------- API Keys -------------------- #
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
NEWS_API_KEY = os.getenv("NEWS_API_KEY")

if not OPENAI_API_KEY:
    raise RuntimeError("OPENAI_API_KEY is not set")

if not NEWS_API_KEY:
    raise RuntimeError("NEWS_API_KEY is not set")

openai_client = OpenAI(api_key=OPENAI_API_KEY)

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/drive.file",
]

# -------------------- Google Auth -------------------- #
def get_gmail_service():
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)
    return build("gmail", "v1", credentials=creds)

def get_drive_service():
    creds = None
    if os.path.exists("token.pickle"):
        with open("token.pickle", "rb") as token:
            creds = pickle.load(token)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(GoogleRequest())
        else:
            flow = InstalledAppFlow.from_client_secrets_file("credentials.json", SCOPES)
            creds = flow.run_local_server(port=0)
        with open("token.pickle", "wb") as token:
            pickle.dump(creds, token)
    return build("drive", "v3", credentials=creds)

# -------------------- Gmail Helper -------------------- #
def create_message(to, subject, message_text):
    message = MIMEText(message_text)
    message["to"] = to
    message["subject"] = subject
    return {"raw": base64.urlsafe_b64encode(message.as_bytes()).decode()}

def send_message(service, user_id, message):
    try:
        return service.users().messages().send(userId=user_id, body=message).execute()
    except Exception as e:
        return {"error": str(e)}

# -------------------- Tools -------------------- #
def send_email_tool(to, subject, body):
    service = get_gmail_service()
    message = create_message(to, subject, body)
    sent = send_message(service, "me", message)
    if isinstance(sent, dict) and sent.get("error"):
        return f"❌ Failed to send email: {sent['error']}"
    return f"📧 Email sent successfully to {to}."

def expand_path(file_path):
    """Automatically expand Desktop/Documents/Downloads including OneDrive paths."""
    home = os.path.expanduser("~")
    onedrive = os.path.join(home, "OneDrive")
    path = file_path.replace("\\", "/").lower()

    if "desktop" in path:
        base = os.path.join(onedrive, "Desktop") if os.path.exists(os.path.join(onedrive, "Desktop")) else os.path.join(home, "Desktop")
    elif "documents" in path or "docs" in path:
        base = os.path.join(onedrive, "Documents") if os.path.exists(os.path.join(onedrive, "Documents")) else os.path.join(home, "Documents")
    elif "downloads" in path:
        base = os.path.join(home, "Downloads")
    else:
        base = home

    filename = os.path.basename(path)
    return os.path.join(base, filename)

def upload_file_tool(file_path, drive_file_name=None):
    try:
        full_path = expand_path(file_path)
        if not os.path.exists(full_path):
            return f"❌ File not found at: {full_path}"

        service = get_drive_service()
        file_name = drive_file_name or os.path.basename(full_path)
        metadata = {"name": file_name}
        media = MediaFileUpload(full_path, resumable=True)
        uploaded = service.files().create(body=metadata, media_body=media, fields="id").execute()
        return f"✅ File '{file_name}' uploaded successfully to Drive. File ID: {uploaded.get('id')}"
    except Exception as e:
        return f"❌ Failed to upload file: {e}"

def fetch_news_tool(query, limit=10, language="en", drive_file_name=None):
    """Fetch latest news and optionally upload them to Drive."""
    language = "en"
    today = datetime.utcnow().date()
    fallback_notice = ""

    # detect "top n"
    top_match = re.search(r"\btop\s*(\d+)\b", query.lower())
    if top_match:
        limit = int(top_match.group(1))

    # extract dates
    dates = search_dates(query or "", settings={'PREFER_DATES_FROM': 'past'})
    if dates:
        if len(dates) == 1:
            from_date = dates[0][1].date()
            to_date = today
        else:
            from_date, to_date = dates[0][1].date(), dates[1][1].date()
    else:
        from_date, to_date = today - timedelta(days=7), today

    def build_url(q, f, t, n):
        return f"https://newsapi.org/v2/everything?q={q}&pageSize={n}&sortBy=publishedAt&language=en&from={f}&to={t}&apiKey={NEWS_API_KEY}"

    url = build_url(query, from_date, to_date, limit)
    response = requests.get(url)

    # fallback for old dates
    if response.status_code != 200:
        data = response.json()
        if data.get("code") == "parameterInvalid":
            fallback_notice = "⚠️ NewsAPI only provides articles from the last 30 days. Showing most recent results instead.\n\n"
            from_date, to_date = today - timedelta(days=7), today
            url = build_url(query, from_date, to_date, limit)
            response = requests.get(url)
        else:
            return f"❌ Failed to fetch news: {response.text}"

    if response.status_code != 200:
        return f"❌ Failed to fetch news: {response.text}"

    data = response.json()
    articles = data.get("articles", [])
    if not articles:
        return f"{fallback_notice}No news found for '{query}' between {from_date} and {to_date}."

    result_text = fallback_notice + f"📰 Top {min(len(articles), limit)} News on '{query}' ({from_date} → {to_date}):\n\n"
    for i, a in enumerate(articles[:limit], 1):
        title = a.get("title", "No title")
        desc = a.get("description", "")
        url = a.get("url", "")
        source = a.get("source", {}).get("name", "Unknown Source")
        published = a.get("publishedAt", "Unknown Date")
        result_text += f"{i}. {title}\nSource: {source}\nDate: {published}\n{desc}\nURL: {url}\n\n"

    # auto upload if requested
    if re.search(r"\b(upload|save|drive)\b", query.lower()):
        try:
            safe_query = re.sub(r"[^a-zA-Z0-9]+", "_", query).strip("_")
            auto_file_name = f"{safe_query}_{today}.txt"
            with open(auto_file_name, "w", encoding="utf-8") as f:
                f.write(result_text)
            upload_message = upload_file_tool(auto_file_name, auto_file_name)
            os.remove(auto_file_name)
            result_text += f"\n\n📤 {upload_message}"
        except Exception as e:
            result_text += f"\n\n⚠️ Failed to save news to Drive: {e}"

    return result_text.strip()

# -------------------- Routes -------------------- #
@app.route("/")
def home():
    return send_from_directory(".", "index.html")

@app.route("/drive_test", methods=["GET"])
def drive_test():
    service = get_drive_service()
    results = service.files().list(pageSize=5, fields="files(id, name)").execute()
    files = results.get("files", [])
    if not files:
        return jsonify({"status": "success", "response": "No files found on Drive."})
    file_list = "\n".join([f"- {f['name']} ({f['id']})" for f in files])
    return jsonify({"status": "success", "response": f"✅ Drive connected:\n{file_list}"})

# -------------------- Main MCP Endpoint -------------------- #
@app.route("/mcp", methods=["POST"])
def handle_mcp_request():
    if not request.is_json:
        return jsonify({"status": "error", "response": "Content-Type must be application/json."}), 415

    data = request.get_json()
    user_request = data.get("request", "").strip()

    print(f"\n🟢 Incoming request: {user_request}")

    try:
        # ---- OpenAI interpretation ----
        print("⏳ Calling OpenAI...")
        response = openai_client.chat.completions.create(
            model="gpt-3.5-turbo",
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are an AI that converts natural language into JSON tool calls.\n"
                        "Respond ONLY with JSON, one per line if multiple, like:\n"
                        '{"tool_call": "fetch_news_tool", "arguments": {"query": "AI", "limit": 5, "language": "en"}}\n'
                        '{"tool_call": "upload_file_tool", "arguments": {"file_path": "ai_news.txt", "drive_file_name": "ai_news"}}\n'
                        "Do NOT include explanations or markdown."
                    ),
                },
                {"role": "user", "content": user_request},
            ],
            temperature=0.3,
            max_tokens=300,
            timeout=20,  # ⏱️ 20 seconds max for OpenAI
        )

        llm_text = response.choices[0].message.content.strip() if response.choices[0].message.content else ""
        if not llm_text:
            print("⚠️ OpenAI returned empty content.")
            return jsonify({"status": "error", "response": "OpenAI returned no response."})

        print(f"🧠 OpenAI output:\n{llm_text}\n")

        # ---- Extract JSON tool calls ----
        json_blocks = re.findall(r"\{[\s\S]*?\}", llm_text)
        if not json_blocks:
            raise ValueError("No valid JSON found in AI response.")

        results = []

        # ---- Process each tool call ----
        for block in json_blocks:
            try:
                # Auto-fix common OpenAI JSON issues
                block_fixed = block.strip()
                if block_fixed.count("{") > block_fixed.count("}"):
                    block_fixed += "}" * (block_fixed.count("{") - block_fixed.count("}"))
                block_fixed = re.sub(r",\s*}", "}", block_fixed)

                llm_response = json.loads(block_fixed)
            except json.JSONDecodeError:
                print(f"⚠️ Skipping invalid JSON block (even after fix):\n{block}")
                continue

            tool_name = llm_response.get("tool_call")
            args = llm_response.get("arguments", {})
            print(f"🛠️ Running tool: {tool_name} with args: {args}")

            if tool_name == "upload_file_tool":
                result = upload_file_tool(args.get("file_path"), args.get("drive_file_name"))

            elif tool_name == "send_email_tool":
                to_addr = args.get("recipient") or args.get("to") or re.search(r"[\w\.-]+@[\w\.-]+\.\w+", user_request)
                if isinstance(to_addr, re.Match):
                    to_addr = to_addr.group(0)
                subject = args.get("subject") or "No Subject"
                body = args.get("body") or user_request
                result = send_email_tool(to_addr, subject, body)

            elif tool_name == "fetch_news_tool":
                print("📰 Fetching news...")
                result = fetch_news_tool(args.get("query", user_request), args.get("limit", 5), args.get("language", "en"))

            else:
                result = f"Unsupported tool: {tool_name}"

            print(f"✅ Tool finished: {tool_name}")
            results.append(result)

        final_output = "\n\n".join(results)
        print("\n✅ Final output ready.\n")
        return jsonify({"status": "success", "response": final_output})

    except Exception as e:
        print(f"❌ Unexpected error: {e}")
        return jsonify({"status": "error", "response": f"Unexpected error: {e}"})
    

# -------------------- Run -------------------- #
if __name__ == "__main__":
    app.run(debug=True)
