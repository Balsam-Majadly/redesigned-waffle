import json
import os
import time
import pandas as pd
from typing import List
from dotenv import load_dotenv
from pydantic import BaseModel
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.common.action_chains import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    StaleElementReferenceException,
)

from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate
from email_utils import send_results_email
from jira_utils import create_jira_issue, attach_file_to_issue
from trello_utils import create_trello_card, attach_file_to_card
from testPlan import process_target_data


load_dotenv(".env")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")


# -----------------------------
# Data Schemas
# -----------------------------
class TestCase(BaseModel):
    id: str
    suite: str
    steps: List[str]
    expected: str
    priority: str


class TestPlan(BaseModel):
    website: str
    suites: List[str]
    cases: List[TestCase]


# -----------------------------
# Website Link Sampler
# -----------------------------
def sample_links(url: str, num_tests: int = 5, depth: int = 1) -> List[str]:
    """Collect a few internal links to test."""
    print("num_tests:", num_tests, "| depth:", depth)
    options = Options()
    options.headless = True
    driver = webdriver.Chrome(service=Service(), options=options)
    visited = set()
    to_visit = [(url, 0)]
    links = []

    while to_visit and len(links) < num_tests:
        current_url, current_depth = to_visit.pop(0)
        if current_url in visited or current_depth > depth:
            continue
        try:
            driver.get(current_url)
            time.sleep(2)
        except Exception:
            continue

        visited.add(current_url)
        elements = driver.find_elements(By.TAG_NAME, "a")
        for elem in elements:
            link = elem.get_attribute("href")
            if link and link.startswith("http") and link not in links:
                links.append(link)
                if current_depth + 1 <= depth:
                    to_visit.append((link, current_depth + 1))
            if len(links) >= num_tests:
                break

    driver.quit()
    print(f"🔗 Collected {len(links)} links")
    return links


# -----------------------------
# HTML Extractor (Multi-Page + Dynamic)
# -----------------------------
def extract_full_html_multi(urls: List[str]) -> str:
    """Extracts combined HTML from multiple URLs with dynamic actions."""
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-gpu")
    driver = webdriver.Chrome(options=options)
    driver.set_window_size(1920, 1080)

    merged_html = ""

    for url in urls:
        print(f"🌐 Visiting: {url}")
        try:
            driver.get(url)
            WebDriverWait(driver, 10).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
            time.sleep(2)

            # Scroll to trigger dynamic content
            last_height = driver.execute_script("return document.body.scrollHeight")
            while True:
                driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
                time.sleep(1.2)
                new_height = driver.execute_script("return document.body.scrollHeight")
                if new_height == last_height:
                    break
                last_height = new_height

            # Try to click a few interactive elements
            interactive = driver.find_elements(
                By.XPATH, "//button | //a | //input[@type='button'] | //input[@type='submit']"
            )
            for el in interactive[:5]:
                try:
                    driver.execute_script("arguments[0].scrollIntoView(true);", el)
                    ActionChains(driver).move_to_element(el).perform()
                    if el.is_displayed() and el.is_enabled():
                        el.click()
                        time.sleep(1)
                except (ElementClickInterceptedException, ElementNotInteractableException, StaleElementReferenceException):
                    continue
                except Exception:
                    continue

            time.sleep(2)
            page_html = driver.page_source
            merged_html += f"\n<!-- START {url} -->\n{page_html}\n<!-- END {url} -->\n"

        except Exception as e:
            print(f"⚠️ Error loading {url}: {e}")
            continue

    driver.quit()
    print("✅ Combined HTML extracted.")
    return merged_html


# -----------------------------
# LLM Test Plan Generator
# -----------------------------
def generate_testplan(url: str, links: List[str], depth: int, num_tests: int) -> TestPlan:
    print("🧠 Extracting full HTML from multiple pages...")
    merged_html = extract_full_html_multi([url] + links)

    llm = ChatOpenAI(model="gpt-4o-mini", api_key=OPENAI_API_KEY, temperature=0.2)

    template = ChatPromptTemplate.from_template("""
    You are an expert QA engineer with extensive experience in web testing.
    Here is the FULL HTML of the target website (multiple pages combined):
    {page_html}

    ### TASK
    Generate a **comprehensive and exhaustive test plan in JSON** covering:
    - Functional, Logic, Verification, Edge/Failure, and Success Scenarios.
    - Suites: Smoke, Navigation, Forms, Functional, Logic, Verification.
    - For each test case: include id, suite, steps, expected, and priority.
    - Use only real elements from HTML (no invention).
    - Consider dynamic flows across pages (like Add to Cart → Checkout → Remove).
    - Test credentials:
        Username: emilys
        Password: emilyspass

    Return ONLY valid JSON.
    """)

    prompt = template.format_messages(page_html=merged_html)
    response = llm.invoke(prompt)

    plan_json = response.content.strip()
    if plan_json.startswith("```json"):
        plan_json = plan_json.replace("```json", "").replace("```", "").strip()

    try:
        parsed = json.loads(plan_json)
    except json.JSONDecodeError:
        raise ValueError("❌ LLM did not return valid JSON:\n" + plan_json)

    cases = []
    suites_dict = parsed.get("suites", {})
    for suite_name, suite_cases in suites_dict.items():
        for c in suite_cases:
            cases.append(TestCase(**c))

    return TestPlan(website=url, suites=list(suites_dict.keys()), cases=cases)


# -----------------------------
# Save Test Plan
# -----------------------------
def save_testplan(plan: TestPlan, base_path: str = "./output"):
    os.makedirs(base_path, exist_ok=True)
    json_path = f"{base_path}/plan.json"
    excel_path = f"{base_path}/Plan.xlsx"

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(plan.dict(), f, indent=2, ensure_ascii=False)

    df = pd.DataFrame([
        {
            "ID": c.id,
            "Suite": c.suite,
            "Steps": " | ".join(c.steps),
            "Expected": c.expected,
            "Priority": c.priority,
        } for c in plan.cases
    ])
    df.to_excel(excel_path, index=False)

    return json_path, excel_path


# -----------------------------
# Main Runner
# -----------------------------
def run_planner(target: str, num_tests: int = 5, depth: int = 1, email: str = "", pm: str = "jira", project_key: str = None):
    process_target_data(target)
    links = sample_links(target, num_tests=num_tests, depth=depth)
    plan = generate_testplan(target, links, depth, num_tests)
    json_path, excel_path = save_testplan(plan)

    print(f"✅ Test Plan generated successfully for {target}!")

    if email:
        send_results_email(email, attachments=[json_path, excel_path])
        print(f"📧 Results sent to: {email}")

    if pm.lower() == "jira" and project_key:
        issue = create_jira_issue(
            f"Test Plan Generated for {target}",
            f"Files generated:\n- {json_path}\n- {excel_path}",
            project_key=project_key
        )
        if issue:
            key = issue.get("key")
            attach_file_to_issue(key, json_path)
            attach_file_to_issue(key, excel_path)

    elif pm.lower() == "trello":
        card = create_trello_card(
            f"Test Plan for {target}",
            f"Files generated:\n- {json_path}\n- {excel_path}"
        )
        if card:
            card_id = card["id"]
            attach_file_to_card(card_id, json_path)
            attach_file_to_card(card_id, excel_path)

    return {"json": json_path, "excel": excel_path}
