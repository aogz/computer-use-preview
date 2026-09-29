# Computer Use Preview

## Quick Start

This section will guide you through setting up and running Gemini Computer Use, using either the Gemini Developer API or Vertex AI. Follow these steps to get started.

### 1. Installation

**Clone the Repository**

```bash
git clone https://github.com/google-gemini/computer-use-preview.git
cd computer-use-preview
```

**Set up Python Virtual Environment and Install Dependencies**

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

**Install Playwright and Browser Dependencies**

```bash
# Install system dependencies required by Playwright for Chrome
playwright install-deps chrome

# Install the Chrome browser for Playwright
playwright install chrome
```

### 2. Configuration
You can get started using either the Gemini Developer API or Vertex AI.

#### A. If using the Gemini Developer API:

You need a Gemini API key to use the agent:

```bash
export GEMINI_API_KEY="YOUR_GEMINI_API_KEY"
```

Or to add this to your virtual environment:

```bash
echo 'export GEMINI_API_KEY="YOUR_GEMINI_API_KEY"' >> .venv/bin/activate
# After editing, you'll need to deactivate and reactivate your virtual
# environment if it's already active:
deactivate
source .venv/bin/activate
```

Replace `YOUR_GEMINI_API_KEY` with your actual key.

#### B. If using the Vertex AI Client:

You need to explicitly use Vertex AI, then provide project and location to use the agent:

```bash
export USE_VERTEXAI=true
export VERTEXAI_PROJECT="YOUR_PROJECT_ID"
export VERTEXAI_LOCATION="YOUR_LOCATION"
```

Or to add this to your virtual environment:

```bash
echo 'export USE_VERTEXAI=true' >> .venv/bin/activate
echo 'export VERTEXAI_PROJECT="your-project-id"' >> .venv/bin/activate
echo 'export VERTEXAI_LOCATION="your-location"' >> .venv/bin/activate
# After editing, you'll need to deactivate and reactivate your virtual
# environment if it's already active:
deactivate
source .venv/bin/activate
```

Replace `YOUR_PROJECT_ID` and `YOUR_LOCATION` with your actual project and location.

#### C. Using a `.env` file (Recommended for local development):

Copy the example environment file and fill in your values:

```bash
cp .env.example .env
```

Then open `.env` and replace the placeholder values with your actual API keys. The project will automatically load this file on startup — no need to manually export environment variables each session.

### 3. Running the Tool

The primary way to use the tool is via the `main.py` script.

**General Command Structure:**

```bash
python main.py --query "Go to Google and type 'Hello World' into the search bar"
```

**Available Environments:**

You can specify a particular environment with the ```--env <environment>``` flag.  Available options:

- `playwright`: Runs the browser locally using Playwright.
- `browserbase`: Connects to a Browserbase instance.
- `webfuse`: Drives a live [Webfuse](https://webfuse.com) Session through its Session MCP Server.

**Local Playwright**

Runs the agent using a Chrome browser instance controlled locally by Playwright.

```bash
python main.py --query="Go to Google and type 'Hello World' into the search bar" --env="playwright"
```

You can also specify an initial URL for the Playwright environment:

```bash
python main.py --query="Go to Google and type 'Hello World' into the search bar" --env="playwright" --initial_url="https://www.google.com/search?q=latest+AI+news"
```

**Browserbase**

Runs the agent using Browserbase as the browser backend. Ensure the proper Browserbase environment variables are set:`BROWSERBASE_API_KEY` and `BROWSERBASE_PROJECT_ID`.

```bash
python main.py --query="Go to Google and type 'Hello World' into the search bar" --env="browserbase"
```

**Webfuse**

Runs the agent against a live Webfuse Session via the [Session MCP Server](https://webfuse.com/docs/docs/5-automation/7-session-mcp-server), which exposes Webfuse's vision-based Automation API (coordinate clicks/typing + screenshots). Unlike Browserbase, Webfuse is not a CDP endpoint, so this environment talks to the Automation API over MCP rather than through Playwright.

Prerequisites (one-time, in Webfuse Studio): create a Space, install the **Automation** app on it, and generate a **Space Automation API key** (prefixed `ak_`).

The reliable path is to open a Session in your browser and pass its ID:

```bash
python main.py --query="Go to Google and type 'Hello World' into the search bar" --env="webfuse"
```

Set `WEBFUSE_AUTOMATION_KEY` and `WEBFUSE_SESSION_ID` (the path segment after the hostname in the session URL). The session ID can also be passed on the command line with `--session_id`, which overrides the environment variable. If your domain is not `webfuse.com`, also set `WEBFUSE_MCP_URL` (e.g. `https://session-mcp.<your-domain>/mcp`).

Alternatively, let the provider start/stop a session for you by setting `WEBFUSE_REST_API_KEY` + `WEBFUSE_SPACE_SLUG` (and `WEBFUSE_SPACE_ID` so it can be ended) instead of `WEBFUSE_SESSION_ID`.

> Note: the Session MCP Server executes on the active tab's owner, and does not expose press-and-hold primitives, so `drag_and_drop` and `mouse_down`/`mouse_up`/`key_down`/`key_up` are best-effort only.

*Dynamic screen size (required):* a Webfuse session's viewport is dynamic, but the Session MCP Server has no built-in tool to report it. The provider ships a small Webfuse Extension (`computers/webfuse/screen_size_extension/`) that registers a custom `get_screen_size` MCP tool; the provider calls it right after connecting, and again whenever the snapshot dimensions change. **Install the extension in your Space** (Session Editor → Extensions → GitHub/upload).

This matters for correctness, not just convenience. A raw `see_guiSnapshot` differs from the coordinate space of an `[x,y]` target in two ways:

- **Scale** — snapshots are in *device* pixels, targets in *CSS* pixels, differing by the session's `devicePixelRatio`.
- **Origin** — the snapshot also captures the Webfuse session UI topbar, which sits *above* the page's origin, so page `y=0` is not the top of the image.

Measured on a real session: a 1815x975 viewport with a 40 CSS px topbar snapshots at 2268x1268 (dpr 1.25). Using that frame directly puts every click 1.25× too far out and ~50px too low. The provider derives both corrections from the reported viewport, then crops the chrome and downscales to CSS pixels, so the space the model normalizes against is exactly the space Webfuse actuates in. Cropping also keeps the model from trying to click Webfuse's own UI, which the Automation API cannot address.

Without the extension neither correction can be derived, the provider falls back to raw snapshot dimensions, and clicks land off target on any session with a topbar or dpr ≠ 1. A warning is printed when that fallback is active.

**Available Models:**

You can choose the model to use by specifying the ```--model <model name>``` flag. Available options on Gemini Developer API and Vertex AI Client:

- `gemini-3.5-flash`: This is the default model.
- `gemini-2.5-computer-use-preview-10-2025`: An earlier computer use preview model.
- `gemini-3-flash-preview`: The preview version of Gemini 3 Flash.

## Agent CLI

The `main.py` script is the command-line interface (CLI) for running the browser agent.

### Command-Line Arguments

| Argument | Description | Required | Default | Supported Environment(s) |
|-|-|-|-|-|
| `--query` | The natural language query for the browser agent to execute. | Yes | N/A | All |
| `--env` | The computer use environment to use. Must be one of the following: `playwright`, `browserbase`, or `webfuse` | No | N/A | All |
| `--initial_url` | The initial URL to load when the browser starts. | No | https://www.google.com | All |
| `--highlight_mouse` | If specified, the agent will attempt to highlight the mouse cursor's position in the screenshots. This is useful for visual debugging. | No | False (not highlighted) | `playwright` |
| `--model` | The model to use. See the "Available Models" section for more information. | No | `gemini-3.5-flash` | All |
| `--session_id` | The Webfuse Session ID to control. Overrides the `WEBFUSE_SESSION_ID` environment variable. | No | N/A | `webfuse` |

### Environment Variables

| Variable | Description | Required |
|-|-|-|
| GEMINI_API_KEY | Your API key for the Gemini model. | Yes |
| BROWSERBASE_API_KEY | Your API key for Browserbase. | Yes (when using the browserbase environment) |
| BROWSERBASE_PROJECT_ID | Your Project ID for Browserbase. | Yes (when using the browserbase environment) |
| WEBFUSE_AUTOMATION_KEY | Space Automation API key (`ak_`) used as the Session MCP Server bearer token. | Yes (when using the webfuse environment) |
| WEBFUSE_MCP_URL | Session MCP Server endpoint. | No (defaults to `https://session-mcp.webfuse.com/mcp`) |
| WEBFUSE_SESSION_ID | ID of an existing running session to control. If set, no session is created or ended for you. | Yes, unless creating a session via the REST variables below |
| WEBFUSE_REST_API_KEY | REST/Company key (`rk_`/`ck_`) used to start/end a session. | Only when auto-creating a session |
| WEBFUSE_SPACE_SLUG | Space slug used to start a session. | Only when auto-creating a session |
| WEBFUSE_SPACE_ID | Numeric Space ID, needed to end an auto-created session. | No (session is left running if unset) |
| WEBFUSE_API_BASE | Base URL of your Webfuse deployment for REST calls. | No (defaults to `https://webfuse.com`) |

## Known Issues

### Playwright Dropdown Menu

On certain operating systems, the Playwright browser is unable to capture `<select>` elements because they are rendered by the operating system. As a result, the agent is unable to send the correct screenshot to the model.

There are several ways to mitigate this.

1. Use the Browserbase option instead of Playwright.
2. Inject a script like [proxy-select](https://github.com/amitamb/proxy-select) to render a custom `<select>` element. You must inject `proxy-select.css` and `proxy-select.js` into each page that has a non-custom `<select>` element. You can do this in the [`Playwright.__enter__`](https://github.com/google-gemini/computer-use-preview/blob/main/computers/playwright/playwright.py#L100) method by adding a few lines of code, like the following (replacing `PROXY_SELECT_JS` and `PROXY_SELECT_CSS` with the appropriate variables):

```python
self._page.add_init_script(PROXY_SELECT_JS)
def inject_style(page):
    try:
        page.add_style_tag(content=PROXY_SELECT_CSS)
    except Exception as e:
        print(f"Error injecting style: {e}")

self._page.on('domcontentloaded', inject_style)
```

Note, option 2 does not work 100% of the time, but is a temporary workaround for certain websites. The better option is to use Browserbase.
