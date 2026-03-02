import os
import json
import re
import base64
import uuid
import httpx
import anthropic
from urllib.parse import urlparse
from flask import Flask, request, jsonify, send_from_directory, Response, stream_with_context
from dotenv import load_dotenv

load_dotenv(override=True)

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
app = Flask(__name__)
_jobs: dict[str, dict] = {}


# ── Tool definitions for Claude ───────────────────────────────────────────────

TOOLS = [
    {
        "name": "get_page_content",
        "description": (
            "Get the current page's visible text, all links, buttons, and form fields. "
            "Call this first to understand what's on the page before taking any action."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "navigate",
        "description": "Navigate the browser to a URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full URL to navigate to."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "click_element",
        "description": (
            "Click a link, button, or any clickable element by its visible text. "
            "Use partial text — the agent will find the best match."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Visible text of the element to click.",
                },
                "element_type": {
                    "type": "string",
                    "enum": ["link", "button", "any"],
                    "description": "Type of element to click. Default: 'any'.",
                },
            },
            "required": ["text"],
        },
    },
    {
        "name": "fill_form_field",
        "description": (
            "Type a value into a form input field. "
            "Identify the field by its label text, placeholder, or input name."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "field_identifier": {
                    "type": "string",
                    "description": "Label, placeholder, name, or id of the input field.",
                },
                "value": {
                    "type": "string",
                    "description": "Value to type into the field.",
                },
            },
            "required": ["field_identifier", "value"],
        },
    },
    {
        "name": "check_checkbox",
        "description": "Tick a checkbox on the page (e.g. consent or opt-out toggles).",
        "input_schema": {
            "type": "object",
            "properties": {
                "label": {
                    "type": "string",
                    "description": "Label text near the checkbox.",
                },
            },
            "required": ["label"],
        },
    },
    {
        "name": "scroll_down",
        "description": "Scroll down to reveal more page content (e.g. footer links).",
        "input_schema": {
            "type": "object",
            "properties": {
                "amount": {
                    "type": "integer",
                    "description": "Pixels to scroll down. Default: 700.",
                },
            },
        },
    },
    {
        "name": "submit_form",
        "description": (
            "Submit the current form by clicking the submit/send button. "
            "Optionally specify the button text to be precise."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "button_text": {
                    "type": "string",
                    "description": "Text on the submit button (optional).",
                },
            },
        },
    },
]


# ── Playwright tool implementations ───────────────────────────────────────────

def _get_page_content(page) -> str:
    data = page.evaluate("""() => {
        const truncate = (s, n) => s ? s.trim().slice(0, n) : '';

        // Links
        const links = [];
        document.querySelectorAll('a[href]').forEach(a => {
            const t = truncate(a.innerText, 80);
            if (t) links.push({type:'link', text:t, href:a.href});
        });

        // Buttons
        const buttons = [];
        document.querySelectorAll('button,input[type=submit],input[type=button]').forEach(b => {
            const t = truncate(b.innerText || b.value, 80);
            if (t) buttons.push({type:'button', text:t});
        });

        // Inputs
        const inputs = [];
        document.querySelectorAll('input:not([type=hidden]),select,textarea').forEach(inp => {
            const labelEl = inp.id ? document.querySelector(`label[for="${inp.id}"]`) : null;
            inputs.push({
                type: 'input',
                inputType: inp.type || inp.tagName.toLowerCase(),
                label: truncate(labelEl?.innerText, 60),
                placeholder: truncate(inp.placeholder, 60),
                name: inp.name || '',
                id: inp.id || '',
            });
        });

        // Page text (first 2000 chars)
        const pageText = truncate(document.body?.innerText, 2000);

        return {title: document.title, url: location.href, text: pageText,
                links: links.slice(0,60), buttons: buttons.slice(0,30), inputs};
    }""")
    return json.dumps(data, ensure_ascii=False)


def _navigate(page, url: str) -> str:
    page.goto(url, wait_until="domcontentloaded", timeout=28_000)
    page.wait_for_timeout(1_500)
    return f"Navigated to {page.url}"


def _click_element(page, text: str, element_type: str = "any") -> str:
    text_lower = text.lower()
    errors = []

    attempts = []
    if element_type in ("link", "any"):
        attempts += [
            lambda: page.get_by_role("link", name=text, exact=False).first.click(timeout=4_000),
            lambda: page.locator(f"a:has-text('{text}')").first.click(timeout=4_000),
        ]
    if element_type in ("button", "any"):
        attempts += [
            lambda: page.get_by_role("button", name=text, exact=False).first.click(timeout=4_000),
            lambda: page.locator(f"button:has-text('{text}')").first.click(timeout=4_000),
        ]
    if element_type == "any":
        attempts += [
            lambda: page.get_by_text(text, exact=False).first.click(timeout=4_000),
        ]

    for attempt in attempts:
        try:
            attempt()
            page.wait_for_timeout(1_200)
            return f"Clicked '{text}' — now on {page.url}"
        except Exception as e:
            errors.append(str(e))

    return f"Could not click '{text}'. Errors: {'; '.join(errors[:2])}"


def _fill_form_field(page, field_identifier: str, value: str) -> str:
    strategies = [
        lambda: page.get_by_label(field_identifier, exact=False).first.fill(value, timeout=3_000),
        lambda: page.get_by_placeholder(field_identifier, exact=False).first.fill(value, timeout=3_000),
        lambda: page.locator(f'[name="{field_identifier}"]').first.fill(value, timeout=3_000),
        lambda: page.locator(f'[id="{field_identifier}"]').first.fill(value, timeout=3_000),
        lambda: page.locator(f'input[type="email"]').first.fill(value, timeout=3_000) if "email" in field_identifier.lower() else (_ for _ in ()).throw(Exception("skip")),
    ]
    for strategy in strategies:
        try:
            strategy()
            return f"Filled '{field_identifier}' with '{value}'"
        except Exception:
            pass
    return f"Could not find field '{field_identifier}'"


def _check_checkbox(page, label: str) -> str:
    try:
        page.get_by_label(label, exact=False).first.check(timeout=3_000)
        return f"Checked checkbox '{label}'"
    except Exception:
        pass
    try:
        page.locator(f"label:has-text('{label}') input[type=checkbox]").first.check(timeout=3_000)
        return f"Checked checkbox near '{label}'"
    except Exception as e:
        return f"Could not check checkbox '{label}': {e}"


def _scroll_down(page, amount: int = 700) -> str:
    # Primary: JavaScript scroll — works on every site regardless of focus
    try:
        page.evaluate(f"window.scrollBy(0, {amount})")
        page.wait_for_timeout(900)
    except Exception:
        # Fallback 1: mouse wheel (requires focus, less reliable)
        try:
            page.mouse.move(640, 400)   # move mouse to centre first
            page.mouse.wheel(0, amount)
            page.wait_for_timeout(800)
        except Exception:
            pass

    # Secondary: PageDown key — catches sites that intercept scroll events
    try:
        page.keyboard.press("PageDown")
        page.wait_for_timeout(300)
    except Exception:
        pass

    return f"Scrolled down {amount}px"


def _submit_form(page, button_text: str = "") -> str:
    if button_text:
        result = _click_element(page, button_text, "button")
        if "Could not" not in result:
            return result

    for selector in [
        'input[type="submit"]',
        'button[type="submit"]',
        "button:has-text('Submit')",
        "button:has-text('Send')",
        "button:has-text('Confirm')",
        "button:has-text('Complete')",
        "button:has-text('Opt Out')",
        "button:has-text('Request')",
    ]:
        try:
            page.locator(selector).first.click(timeout=3_000)
            page.wait_for_timeout(1_500)
            return f"Submitted form — now on {page.url}"
        except Exception:
            pass
    return "Could not find a submit button"


def _dispatch_tool(name: str, inp: dict, page) -> str:
    if name == "get_page_content":
        return _get_page_content(page)
    if name == "navigate":
        return _navigate(page, inp["url"])
    if name == "click_element":
        return _click_element(page, inp["text"], inp.get("element_type", "any"))
    if name == "fill_form_field":
        return _fill_form_field(page, inp["field_identifier"], inp["value"])
    if name == "check_checkbox":
        return _check_checkbox(page, inp["label"])
    if name == "scroll_down":
        return _scroll_down(page, inp.get("amount", 700))
    if name == "submit_form":
        return _submit_form(page, inp.get("button_text", ""))
    return f"Unknown tool: {name}"


# ── SSE helper ────────────────────────────────────────────────────────────────

def sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _drain(events: list):
    while events:
        yield events.pop(0)


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route("/opt-out-start", methods=["POST"])
def opt_out_start():
    data = request.get_json() or {}
    job_id = str(uuid.uuid4())[:8]
    _jobs[job_id] = data
    return jsonify({"job_id": job_id})


@app.route("/opt-out-stream/<job_id>")
def opt_out_stream(job_id: str):
    job = _jobs.pop(job_id, None)
    if not job:
        return Response(
            sse("error", {"message": "Job not found. Please try again."}),
            content_type="text/event-stream",
        )

    target_url  = job.get("url", "").strip()
    first_name  = job.get("first_name", "")
    last_name   = job.get("last_name", "")
    email       = job.get("email", "")
    phone       = job.get("phone", "")
    address     = job.get("address", "")
    city        = job.get("city", "")
    state       = job.get("state", "")
    zip_code    = job.get("zip_code", "")

    def generate():
      try:
        from playwright.sync_api import sync_playwright

        buf: list[str] = []

        def emit(event_type: str, data: dict):
            buf.append(sse(event_type, data))

        def snap(caption: str = ""):
            # Never let a screenshot failure crash the stream
            try:
                img = base64.b64encode(
                    page.screenshot(type="jpeg", quality=72)
                ).decode()
                emit("screenshot", {"image": img, "url": page.url, "caption": caption})
            except Exception:
                pass

        def keepalive():
            # SSE comment — keeps the HTTP connection alive during long operations
            buf.append(": keepalive\n\n")

        emit("status", {"message": "Launching browser…"})
        yield from _drain(buf)

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=False, slow_mo=90)
            page = browser.new_page(
                viewport={"width": 1280, "height": 800},
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/120.0.0.0 Safari/537.36"
                ),
            )

            # Navigate to start URL
            emit("status", {"message": f"Opening {target_url}…"})
            yield from _drain(buf)
            try:
                page.goto(target_url, wait_until="domcontentloaded", timeout=28_000)
                page.wait_for_timeout(1_500)
                snap("Page loaded")
            except Exception as e:
                emit("error", {"message": f"Could not load {target_url}: {e}"})
                yield from _drain(buf)
                browser.close()
                return

            yield from _drain(buf)

            # ── System prompt ─────────────────────────────────────────────
            user_lines = [f"  Name:  {first_name} {last_name}".strip()]
            if email:    user_lines.append(f"  Email:   {email}")
            if phone:    user_lines.append(f"  Phone:   {phone}")
            if address:  user_lines.append(f"  Address: {address}")
            if city:     user_lines.append(f"  City:    {city}")
            if state:    user_lines.append(f"  State:   {state}")
            if zip_code: user_lines.append(f"  ZIP:     {zip_code}")
            user_block = "\n".join(user_lines)

            system = (
                "You are a privacy rights assistant. Your sole task is to complete "
                "an opt-out of sale/sharing of personal information request on behalf of the user.\n\n"
                f"User details:\n{user_block}\n\n"
                "Step-by-step process:\n"
                "1. Call get_page_content to read the current page.\n"
                "2. Search for opt-out related links such as:\n"
                '   "Do Not Sell My Personal Information"\n'
                '   "Do Not Sell or Share My Personal Information"\n'
                '   "Your Privacy Choices"\n'
                '   "Opt Out of Sale"\n'
                '   "Privacy Rights"\n'
                "3. If not found, scroll_down 2–3 times to reveal footer links.\n"
                "4. Click the relevant opt-out link.\n"
                "5. On the opt-out page, read the content and fill any form fields.\n"
                "6. Check any required consent/confirmation checkboxes.\n"
                "7. Submit the form.\n"
                "8. Read the confirmation and report the result to the user.\n\n"
                "Important:\n"
                "- Many opt-out links are buried in the website footer.\n"
                "- Some sites use cookie consent managers — look for a 'Do Not Sell' toggle.\n"
                "- If a CAPTCHA appears, report it and stop.\n"
                "- When done, provide a clear confirmation of what was submitted.\n"
                "- If no opt-out option is found after thorough searching, say so clearly."
            )

            messages = [{
                "role": "user",
                "content": (
                    f"Please opt me out of the sale and sharing of my personal information on {target_url}."
                ),
            }]

            MAX_TURNS = 20

            for _ in range(MAX_TURNS):
                # Keepalive before Claude API call (can take 5–30s)
                keepalive()
                yield from _drain(buf)

                try:
                    response = client.messages.create(
                        model="claude-sonnet-4-6",
                        max_tokens=2_048,
                        system=system,
                        tools=TOOLS,
                        messages=messages,
                    )
                except Exception as api_err:
                    emit("error", {"message": f"Claude API error: {api_err}"})
                    yield from _drain(buf)
                    break

                messages.append({"role": "assistant", "content": response.content})

                # Stream any text Claude wrote
                for block in response.content:
                    if hasattr(block, "text") and block.text.strip():
                        emit("agent_text", {"text": block.text})

                yield from _drain(buf)

                if response.stop_reason == "end_turn":
                    emit("done", {})
                    yield from _drain(buf)
                    break

                if response.stop_reason != "tool_use":
                    emit("done", {})
                    yield from _drain(buf)
                    break

                # Execute tools
                tool_results = []
                for block in response.content:
                    if block.type != "tool_use":
                        continue

                    emit("action", {
                        "tool": block.name,
                        "label": _action_label(block.name, block.input),
                    })
                    yield from _drain(buf)

                    try:
                        result = _dispatch_tool(block.name, block.input, page)
                        page.wait_for_timeout(600)
                        snap(_action_label(block.name, block.input))
                    except Exception as exc:
                        result = f"Tool error: {exc}"

                    emit("tool_result", {"tool": block.name, "result": result[:300]})
                    yield from _drain(buf)

                    tool_results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": result,
                    })

                messages.append({"role": "user", "content": tool_results})

            browser.close()

      except Exception as top_err:
          # Last-resort: surface any crash as an SSE error event instead of a silent drop
          try:
              yield sse("error", {"message": f"Unexpected error: {top_err}"})
          except Exception:
              pass

    resp = Response(stream_with_context(generate()), content_type="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


def _action_label(tool_name: str, inp: dict) -> str:
    labels = {
        "get_page_content": "Reading page content",
        "navigate":         f"Navigating to {inp.get('url', '')[:60]}",
        "click_element":    f"Clicking '{inp.get('text', '')}'",
        "fill_form_field":  f"Filling '{inp.get('field_identifier', '')}' → '{inp.get('value', '')}'",
        "check_checkbox":   f"Checking '{inp.get('label', '')}'",
        "scroll_down":      f"Scrolling down {inp.get('amount', 700)}px",
        "submit_form":      f"Submitting form",
    }
    return labels.get(tool_name, tool_name)


@app.route("/suggest-urls", methods=["POST"])
def suggest_urls():
    """
    Validate a user-supplied URL. If unreachable or malformed, ask Claude to
    suggest likely correct URLs and return them as selectable options.
    """
    raw = (request.get_json() or {}).get("url", "").strip()
    if not raw:
        return jsonify({"error": "url is required"}), 400

    # ── 1. Normalise ──────────────────────────────────────────────────────────
    if re.match(r"^https?://", raw):
        normalized = raw
    elif "." in raw:
        normalized = "https://" + raw.lstrip("/")
    else:
        # Looks like a bare company name (e.g. "amazon", "target")
        normalized = f"https://www.{raw}.com"

    # ── 2. Try to reach it ────────────────────────────────────────────────────
    reachable = False
    final_url = normalized
    try:
        resp = httpx.get(
            normalized,
            follow_redirects=True,
            timeout=8,
            headers={"User-Agent": "Mozilla/5.0 (compatible; PrivacyBot/1.0)"},
        )
        reachable = resp.status_code < 400
        final_url = str(resp.url)
    except Exception:
        reachable = False

    if reachable:
        return jsonify({"reachable": True, "url": final_url})

    # ── 3. URL unreachable — ask Claude for suggestions ───────────────────────
    msg = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=512,
        messages=[{
            "role": "user",
            "content": (
                f'The user typed "{raw}" as a website URL, but it appears to be invalid or unreachable. '
                "Suggest 4–6 real, well-known websites they most likely intended to visit "
                "(focus on popular retailers, tech companies, social media, streaming, or service sites). "
                "Return ONLY a valid JSON array, no other text:\n"
                '[{"url":"https://...","label":"Site Name — short description"}]'
            ),
        }],
    )
    try:
        text = msg.content[0].text.strip()
        m = re.search(r"\[.*?\]", text, re.DOTALL)
        suggestions = json.loads(m.group()) if m else []
    except Exception:
        suggestions = []

    # Always include the normalised URL as a fallback option
    suggestions.append({"url": normalized, "label": f"Use '{normalized}' anyway"})

    return jsonify({"reachable": False, "url": normalized, "suggestions": suggestions})


@app.route("/")
def index():
    return send_from_directory(".", "index.html")


if __name__ == "__main__":
    app.run(debug=True, use_reloader=False, port=5002, threaded=True)
