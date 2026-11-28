import json
import os
from datetime import datetime, timedelta, timezone
import requests
from google import genai
from google.oauth2 import service_account
from googleapiclient.discovery import build

# 從環境變數讀取密鑰（部署在 GitHub 時會由 GitHub Secrets 自動填入）
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
LINE_TOKEN = os.environ["LINE_CHANNEL_ACCESS_TOKEN"]
LINE_USER_ID = os.environ["LINE_USER_ID"]
GOOGLE_DOC_ID = os.environ["GOOGLE_DOC_ID"]
SERVICE_ACCOUNT_JSON = os.environ["SERVICE_ACCOUNT_JSON"]

# PubMed 檢索關鍵字（可依你的研究主題修改）
SEARCH_QUERY = '("Sepsis"[Mesh] OR "Sepsis"[tiab]) AND "Nursing"[tiab]'
MAX_RESULTS = 1


def fetch_pubmed_abstract(query: str, max_results: int = 1):
    """向 PubMed 資料庫查詢最新文獻並抓取 XML 內容"""
    search_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    search_params = {
        "db": "pubmed",
        "term": query,
        "retmax": max_results,
        "sort": "pub+date",
        "retmode": "json",
    }
    search_resp = requests.get(search_url, params=search_params, timeout=30)
    search_resp.raise_for_status()
    id_list = search_resp.json().get("esearchresult", {}).get("idlist", [])
    if not id_list:
        return None

    fetch_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
    fetch_params = {
        "db": "pubmed",
        "id": ",".join(id_list),
        "retmode": "xml",
    }
    fetch_resp = requests.get(fetch_url, params=fetch_params, timeout=30)
    fetch_resp.raise_for_status()
    return fetch_resp.text


def load_skill_files():
    """讀取技能資料夾內的總指揮、評讀準則與輸出範本"""
    base_dir = "skills/ebm-abstract-appraiser"
    with open(f"{base_dir}/SKILL.md", "r", encoding="utf-8") as f:
        skill_md = f.read()
    with open(f"{base_dir}/reference/casp_check_rules.md", "r", encoding="utf-8") as f:
        ref_md = f.read()
    with open(f"{base_dir}/assets/appraisal_output_template.md", "r", encoding="utf-8") as f:
        asset_md = f.read()
    return skill_md, ref_md, asset_md


def run_ai_appraisal(pubmed_xml: str) -> str:
    """將技能規則、檢核準則、輸出範本與文獻一起交給 Gemini 評讀"""
    skill_md, ref_md, asset_md = load_skill_files()
    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = f"""
你是一位嚴謹的實證文獻評讀助手。請完全依照以下技能設定、檢核準則與輸出範本進行評讀，若原文未提及具體數據請如實標註，不可自行編造。

[技能說明 SKILL.md]
{skill_md}

[評讀檢核準則 reference/casp_check_rules.md]
{ref_md}

[輸出範本 assets/appraisal_output_template.md]
{asset_md}

請針對以下 PubMed 文獻內容產出評讀報告，並控制在約 1200 字以內，方便在手機與文件中閱讀：
{pubmed_xml[:15000]}
"""
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        contents=prompt,
    )
    return response.text or "本次未產生評讀內容。"


def append_to_google_doc(doc_id: str, service_account_json_str: str, content_text: str):
    """將本次評讀結果追加寫入指定的 Google Docs 文件尾端"""
    creds_info = json.loads(service_account_json_str)
    scopes = ["https://www.googleapis.com/auth/documents"]
    creds = service_account.Credentials.from_service_account_info(creds_info, scopes=scopes)
    docs_service = build("docs", "v1", credentials=creds)

    doc = docs_service.documents().get(documentId=doc_id).execute()
    body_content = doc.get("body", {}).get("content", [])
    end_index = 1
    if body_content:
        last_element = body_content[-1]
        end_index = max(1, last_element.get("endIndex", 2) - 1)

    tw_now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    block_to_insert = (
        f"\n\n==============================\n"
        f"歸檔時間：{tw_now} (UTC+8)\n"
        f"==============================\n\n"
        f"{content_text}\n"
    )

    docs_service.documents().batchUpdate(
        documentId=doc_id,
        body={
            "requests": [
                {
                    "insertText": {
                        "location": {"index": end_index},
                        "text": block_to_insert,
                    }
                }
            ]
        },
    ).execute()
    print("已成功寫入 Google Docs 留存檔案庫。")


def send_line_message(text: str):
    """透過 LINE Messaging API 推播訊息到指定使用者或群組"""
    url = "https://api.line.me/v2/bot/message/push"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {LINE_TOKEN}",
    }
    payload = {
        "to": LINE_USER_ID,
        "messages": [
            {
                "type": "text",
                "text": text[:4900],
            }
        ],
    }
    resp = requests.post(url, headers=headers, json=payload, timeout=30)
    resp.raise_for_status()
    print("已成功推播至 LINE。")


if __name__ == "__main__":
    print("步驟 A：正在抓取 PubMed 最新文獻...")
    xml_data = fetch_pubmed_abstract(SEARCH_QUERY, MAX_RESULTS)

    if not xml_data:
        print("本次未抓到符合條件的新文獻。")
    else:
        print("步驟 B：正在執行 ebm-abstract-appraiser 評讀...")
        report_text = run_ai_appraisal(xml_data)

        print("步驟 C：正在寫入 Google Docs 留存檔案庫...")
        append_to_google_doc(GOOGLE_DOC_ID, SERVICE_ACCOUNT_JSON, report_text)

        print("步驟 D：正在推播至 LINE...")
        send_line_message(report_text)

        print("全部流程執行完成！")
