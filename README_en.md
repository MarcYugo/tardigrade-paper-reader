<div align="center">
  <table border="0" cellspacing="0" cellpadding="0">
    <tr>
      <td align="center" valign="middle">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="./paper-trans-to-html/frontend/logo/tardigrade3-light.svg">
          <img src="./paper-trans-to-html/frontend/logo/tardigrade3.svg" alt="Tardigrade Logo" width="40" height="40">
        </picture>
      </td>
      <td align="left" valign="middle">
        <h2 style="font-family: 'Segoe Script', 'Ink Free', 'Bradley Hand', 'Comic Sans MS', 'DengXian', sans-serif; font-weight: 600; letter-spacing: 0.5px;">Tardigrade Paper Reader · PDF to HTML</h2>
      </td>
    </tr>
  </table>
</div>


Tardigrade is a paper reading system for individuals and small teams. It parses PDFs into layout pages that can be read in the browser, and provides translation, highlighting, notes, citation jumping, table of contents, reading history, paper sharing, note export, and AI-assisted reading.

[简体中文](./README.md) | **English**

> AI-assisted tools: Deepseek-v4-flash / Deepseek-v4.1-flash / GPT-6-Luna + VScode copilot

> For personal use — take it if you need it
> (Suitable for individuals / research groups / small labs)

## Updates

```mermaid
%%{init: {
  "theme": "base",
  "themeVariables": {
    "fontFamily": "Segoe UI, Microsoft YaHei, PingFang SC, sans-serif",
    "fontSize": "14px",
    "primaryColor": "#eef4fa",
    "primaryTextColor": "#26333f",
    "primaryBorderColor": "#d3e0ee",
    "lineColor": "#c9d8e8",
    "textColor": "#26333f",
    "cScale0": "#e5eef8",
    "cScale1": "#f7eee7",
    "cScale2": "#e5eef8",
    "cScaleLabel0": "#26333f",
    "cScaleLabel1": "#3b302a",
    "cScaleLabel2": "#26333f"
  },
  "themeCSS": ".timeline text { fill: #26333f !important; font-size: 14px !important; font-weight: 500 !important; line-height: 1.5 !important; } .timeline .section-title, .timeline text.sectionTitle, .timeline .section { fill: currentColor !important; opacity: 0.65 !important; font-weight: 600 !important; } .timeline-node circle { fill: #eef4fa !important; stroke: #bcd1e6 !important; } .timeline-node line, .timeline .lineWrapper line { stroke: currentColor !important; opacity: 0.25 !important; } .timeline-title, .timeline text.timeline-title, text.timeline-title, .chartTitleText, .flowchartTitleText, text.title { fill: currentColor !important; font-size: 17px !important; font-weight: 600 !important; }"
}}%%
timeline
    title Tardigrade Paper Reader Timeline
    section 2026-10
        10/8 : Separate surya and pymupdf parsing
             : Independent parsing and rendering paths
             : Fix formula / image ghosting
             : Add table rendering
             : Support multiple translation languages
             : Markdown rendering in AI-assisted reading
        10/11 : Add Unlimited-OCR parsing path
              : Change table style to three-line tables
        10/16 : Three paths: local / surya / OCR
              : All support reference link display
        10/30 : Add local parsing solution
              : pymupdf + OXR + texify + SLANet
              : Best for LaTeX-compiled PDFs
              : Persistent reference cards
              : Support author-year citations
              : Formula support in translation cards
    section 2026-11
        11/7 : Unlimited-OCR supports official API
             : Add AI-assisted reading Agent
             : Support content / note locating
             : Support assisted note writing
             : New tardigrade-style logo
        11/9 : Split Agent features
             : Add note export feature
             : Support reference validation
             : AI-assisted reading becomes capsule card
        11/12 : Frontend layout and element adjustments
              : Zoom step changed to 5%
              : Support wheel / drag zoom
        11/20 : Academic search moved to export view
              : Add note image export
              : Mechanical export + Agent export
              : Zoom transition animations
        11/28 : Agent communication module
    section 2026-12
        12/5 : Upgrade communication transport to TLS 1.3
             : Integrate hybrid key exchange
             : Store transfer key digests instead of raw keys
             : Add reference verification dialog
             : Add drag resizing to the assisted-reading dialog
             : Fix capsule-card animations
        12/8 : Optimize MongoDB data-storage design
             : Configure via environment variables
             : Agent-assisted reading becomes asynchronous
             : Add more LLM providers
        12/14 : Add paper folder organization
              : Fix Traditional Chinese target language to zh-HK
        12/16 : Split Agent skills and tools
              : Add reference verification skill
              : Superscript citation parsing on the OCR path
              : Image / formula / table notes
        12/17 : Conversation context becomes TOC + notes
              : Load paper content on demand
              : LLM API switched to Responses
              : Support image input
              : TOC extraction merged into the Agent
              : Extract headings every 10 pages
              : Page elements can be added to the session
              : All Agent skills run asynchronously
```

<details>
<summary>📋 View detailed update notes (click to expand)</summary>

1. [26/10/8] Separated surya parsing from pymupdf parsing. The PDF parsing and rendering paths are now independent, which fixes formula and image ghosting in surya parsing, and adds table rendering.
   
   <center>
    <img src="./function_display/formulas.png" width=400px><img src="./function_display/tables.png" width=400px>
   </center>

2. [26/10/8] Added multiple target languages for translation.
   
   <center>
   <img src="./function_display/translate.png" width=400px>
   </center>

3. [26/10/8] Added Markdown-style rendering to AI-assisted reading.
4. [26/10/11] Added the Unlimited-OCR parsing and rendering path, and changed the table rendering style to three-line tables.
   
   <center><img src="./function_display/table-style.png" width=400px></center>

5. [26/10/16] Added reference link display for local pymupdf parsing / surya parsing / unlimited-ocr parsing, so references no longer need to be looked up manually. unlimited-ocr parsing is unstable (it seems less reliable after the 26/10/14 update).
   
   <center><img src="./function_display/citation2.png" width=400px></center>
   <center><img src="./function_display/citation3.png" width=400px></center>

6. [26/10/30] a. Added a local parsing solution using pymupdf + OXR layout analysis model + quantized texify + SLANet, which works well for PDFs compiled from LaTeX; b. Improved reference display: persistent info cards and author-year citation display; c. Translation cards can now display formulas.
   
   <center><img src="./function_display/translate-formula2.png" width=400px></center>

7. [26/11/7] a. Unlimited-OCR now supports calls to the official API; b. Added an Agent for AI-assisted reading that can locate related paper content / notes through chat and help write note content; c. New logo (tardigrade triangular 3D art collage style).

8. [26/11/9] a. Split Agent features; b. Added note export (Agent analysis and summary; validating references requires configuring a search API key in settings); c. AI-assisted reading is now shown as a bottom capsule card (see feature 5 for how to open and collapse it). 

9. [26/11/12] Adjusted frontend page display and element layout. Reading view zoom now uses 5% steps with wheel zoom / drag zoom.

10. [26/11/20] a. Moved the academic search view into the export view, and merged the agents into skills of a single agent; b. Added note image export (mechanical export and Agent export), see feature 6 for examples; c. Added zoom transition animations, covering actions such as paper pages / settings and note indentation;

11. [26/11/28] Added the Agent communication module.

12. [26/12/5] Changed the communication module transport to TLS 1.3 with hybrid key exchange; changed transfer-key storage to digest-based storage, storing hashed keys; added the reference verification dialog; added drag resizing to the assisted-reading dialog; and fixed capsule-card animations.

13. [26/12/8] Optimized the MongoDB data-storage design; changed the way environment variables are configured; made agent-assisted reading asynchronous; added more LLM providers.

14. [26/12/14] Added paper folder organization; fixed the Traditional Chinese translation target language to zh-HK.

15. [26/12/16] Split Agent skills and tools, and added a reference verification skill; added superscript citation format parsing and display for references on the unlimited-ocr parsing path; added image, formula, and table notes;

16. [26/12/17] Changed the assisted-reading conversation context to TOC + notes, so the agent loads paper content on demand based on the conversation; switched the LLM interface to Responses and added image input support; merged LLM TOC extraction into the agent and changed it to input 10 pages at a time for heading extraction, avoiding feeding an entire very long document into the context window and accommodating locally deployed small models with shorter context windows; elements on the reading page can be selected and added to the conversation; all agent skills now execute asynchronously.

</details>

## Architecture

See [paper-trans-to-html/README.md](./paper-trans-to-html/README.md) for the architecture design.

```mermaid
%%{init: {'theme':'base','themeVariables':{'fontFamily':'Inter, -apple-system, Segoe UI, PingFang SC, Microsoft YaHei, sans-serif','fontSize':'13px','lineColor':'#8fa1b3','textColor':'#243447','primaryColor':'#ffffff','primaryTextColor':'#243447','primaryBorderColor':'#cfd8e3','edgeLabelBackground':'#ffffff','clusterBkg':'#ffffff','clusterBorder':'#d8e0ea'},'flowchart':{'curve':'basis','nodeSpacing':30,'rankSpacing':44,'padding':12}}}%%
flowchart TB
    subgraph FE["① Presentation layer · Browser — vanilla HTML / CSS / JS · no framework · no build"]
        FE1["Login · Sign-up<br/>login.html / login.js"]
        FE2["Paper list · Sharing<br/>index.html / home.js"]
        FE3["Reader assembly<br/>reader.html / reader2.js"]
        FE4["Layout rendering · three backends<br/>core / items"]
        FE5["Sentence zoom · Selection translation<br/>select / bar / translate"]
        FE6["Notes · AI · Citations · TOC<br/>r2-notes / r2-ai / r2-refs / katex"]
    end

    subgraph AG["⑤ Agent runtime · backend/agents"]
        AG1["Runtime agent.py<br/>tool loop · conversation-history cleanup and management"]
        AG2["LLM access llm.py<br/>Responses API · streaming · tool_calls"]
        AG3["Skill · Assisted reading<br/>TOC + on-demand section reading · locate"]
        AG4["Skill · Note export<br/>verify references · generate report"]
        AG5["Skill · Note images<br/>generate drawing code"]
        AG6["Skill · Comm bridge<br/>transfer key · consume / reply"]
        AG7["Skill · TOC extraction<br/>detect headings every 10 pages"]
        AG8["Skill · Reference check<br/>extract metadata · academic search"]
        AG1 ~~~ AG2 ~~~ AG3 ~~~ AG4 ~~~ AG5 ~~~ AG6 ~~~ AG7 ~~~ AG8
    end

    subgraph CORE[" "]
        subgraph CHAIN["⑥ Parsing chain · three independent backends"]
            direction LR
            P1["Local solution<br/>pymupdf + OXR + texify + SLANet"]
            P2["Surya 2<br/>inference service :8060"]
            P3["Unlimited-OCR<br/>:9010 / official API"]
        end
        subgraph CAP["③ Capability layer · domain modules"]
            C1["Unified PDF parsing entry point pdf_parser<br/>unified contract parse_pdf"]
            C2["Document assembly converter<br/>documents + figures"]
            C3["Citation mapping pdf_refs<br/>three strategies · fully local"]
            C4["Translation translate<br/>batch · cache · fallback"]
            C5["AI reading ai_read<br/>summary · streaming chat"]
            C6["Note export notes_out<br/>data · images · reference check"]
            C1 ~~~ C2 ~~~ C3 ~~~ C4 ~~~ C5 ~~~ C6
        end
        subgraph APP["② Application layer · FastAPI monolith app.py"]
            A1["HTTP API + static hosting<br/>AuthGate · 302 / 401"]
            A2["Accounts / sessions / preferences<br/>auth.py · settings.py · PBKDF2"]
            A3["server/api split by domain<br/>auth · papers · reading · sharing · toc<br/>ai · export · transfer · translate · system"]
            A1 ~~~ A2 ~~~ A3
        end
        subgraph STOR["④ Storage layer · storage / mongo_store"]
            S1["Storage assembly<br/>APP_STORAGE auto / mongo / json"]
            S2["Mongo · GridFS<br/>collection IO · figure storage"]
            S3["Local JSON fallback<br/>data/ · hot switch"]
            S1 ~~~ S2
            S1 ~~~ S3
        end
    end

    subgraph INFRA["⑦ External services · parsing services / sandbox / comm module / database"]
        I4["LLM services<br/>Ollama · vLLM · SGLang"]
        I3[("MongoDB · GridFS<br/>papers / reading / accounts and figure data")]
        I6["Surya 2 service<br/>surya_doc_parse_service"]
        I7["Unlimited-OCR service<br/>unlimited_ocr_service · official API"]
        I1["draw-sandbox :8090<br/>drawing sandbox"]
        I2["agent_comm_service<br/>Redis Streams · comm gateway"]
        I5["Academic search<br/>OpenAlex · Crossref · arXiv · web search"]
    end

    %% ── Presentation layer → Application layer ──
    FE1 ==>|"HTTP"| A1
    FE2 ==>|"fetch"| A1
    FE3 ==>|"fetch / SSE"| A1

    %% ── Application layer internals ──
    A1 ==>|"auth / preferences"| A2
    A2 ==>|"route dispatch"| A3

    %% ── Application layer → Capability layer ──
    A1 ==>|"parse_pdf"| C1
    A3 -->|"citation mapping"| C3
    A3 -->|"batch translation"| C4
    A3 -->|"summary / chat"| C5
    A3 -->|"note export"| C6

    %% ── Application layer → Storage layer / Agent ──
    A3 ==>|"session / preference IO"| S1
    A1 ==>|"SSE / report"| AG1

    %% ── Capability layer internals → Storage layer ──
    C1 ==>|"layout JSON"| C2
    C2 -->|"documents / figures"| S2
    S1 ==>|"read / write"| S2
    S1 -.->|"auto fallback"| S3

    %% ── Parsing chain → Capability layer (A3 ~~~ P2 is only a layout constraint: it pins the
    %%    whole parsing chain above the capability layer; the order in which the edges are declared
    %%    sets the left-to-right order within the chain: Local solution / Surya 2 / Unlimited-OCR) ──
    A3 ~~~ P2
    P3 ==> C1
    P2 ==> C1
    P1 ==>|"switch per account"| C1

    %% ── Agent internals ──
    AG1 ==>|"streaming / tool_calls"| AG2
    AG1 ==> AG3
    AG1 ==> AG4
    AG1 ==> AG5
    AG1 ==> AG6
    AG1 ==> AG7
    AG1 ==> AG8

    %% ── Agent skills → Capability layer (reuse) ──
    AG3 -.->|"reuse ai_read"| C5
    AG4 -.->|"reuse notes_out"| C6

    %% ── External services ──
    AG2 -.->|"chat"| I4
    P2 -.->|"call"| I6
    P3 -.->|"call"| I7
    AG5 -.->|"drawing code"| I1
    AG6 -.->|"consume / reply"| I2
    C6 -.->|"reference check"| I5
    S2 ==>|"persist"| I3

    %% ── Layout skeleton (invisible) ──
    AG6 ~~~ I4
    C6 ~~~ I1
    C6 ~~~ I2
    C6 ~~~ I3

    classDef feN fill:#f7f9fc,stroke:#c3cfdd,stroke-width:1.2px,color:#243447
    classDef agN fill:#faf8f5,stroke:#d6c9b8,stroke-width:1.2px,color:#3d3428
    classDef capN fill:#f4f7fa,stroke:#a8bccf,stroke-width:1.2px,color:#1f3242
    classDef appN fill:#f5f7f9,stroke:#9db0c0,stroke-width:1.2px,color:#22303c
    classDef stoN fill:#f2f5f4,stroke:#9fb5ab,stroke-width:1.2px,color:#22382f
    classDef chN fill:#f3f7f4,stroke:#a3bfa8,stroke-width:1.2px,color:#26382c
    classDef infN fill:#f4f3f1,stroke:#b8b0a4,stroke-width:1.2px,color:#33302a
    classDef dbN fill:#2e3a45,stroke:#2e3a45,stroke-width:1.2px,color:#eef2f6

    class FE1,FE2,FE3,FE4,FE5,FE6 feN;
    class AG1,AG2,AG3,AG4,AG5,AG6,AG7,AG8 agN;
    class C1,C2,C3,C4,C5,C6 capN;
    class A1,A2,A3 appN;
    class S1,S2,S3 stoN;
    class P1,P2,P3 chN;
    class I4,I6,I7,I1,I2,I5 infN;
    class I3 dbN;

    style FE fill:#fbfcfe,stroke:#dfe6ee,stroke-width:1.4px,color:#33475b
    style AG fill:#fbfaf8,stroke:#e6ddcf,stroke-width:1.4px,color:#4a4034
    style CORE fill:#ffffff,stroke:#d8e0ea,stroke-width:1.4px,color:#33475b
    style CAP fill:#f8fafc,stroke:#c6d3e0,stroke-width:1.2px,color:#33475b
    style APP fill:#f8f9fb,stroke:#c9d2dd,stroke-width:1.2px,color:#33475b
    style STOR fill:#f7faf8,stroke:#c4d6cd,stroke-width:1.2px,color:#33475b
    style CHAIN fill:#f8fbf8,stroke:#cfe0d2,stroke-width:1.4px,color:#33475b
    style INFRA fill:#faf9f7,stroke:#ddd6cb,stroke-width:1.4px,color:#4a4034
```

## PDF Parsing Module

Parses paper PDFs into **data that can reproduce the original layout** (text blocks + figures, preserving original coordinates, font sizes, and fonts). Three parsing methods are provided; their output structure is identical, so the frontend needs no changes.

<table>
	<thead>
		<tr>
			<th align="center" width="18%">Parsing method</th>
			<th align="center" width="24%">Dependencies and deployment</th>
			<th align="center">Core capabilities</th>
			<th align="center" width="26%">Use cases / notes</th>
		</tr>
	</thead>
	<tbody>
		<tr>
			<td align="center"><strong>🖥️ Local parsing</strong><br><sub>pymupdf + OXR + texify + SLANet</sub></td>
			<td>No GPU or external services required, works right after installation<br><sub>Models must be downloaded in advance, see <a href="./paper-trans-to-html/backend/pdf_parser/local_parse_pipeline/README.md">local_parse_pipeline/README.md</a></sub></td>
			<td>
				<ul>
					<li>Text restored according to the original PDF line boxes, font sizes, fonts, and colors</li>
					<li>Figures extracted automatically (embedded images and vector charts), filtering out full-page backgrounds and overly small images</li>
					<li>Display and inline formulas handled via font recognition + texify conversion</li>
				</ul>
			</td>
			<td><strong>Fallback</strong> when the other methods are unavailable; gives the best results for PDFs compiled from LaTeX</td>
		</tr>
		<tr>
			<td align="center"><strong>📄 Surya</strong><br><sub>Surya 2 inference service</sub></td>
			<td>Connects to server-side layout analysis and full-page recognition<br><sub>See <code>services/surya_doc_parse_service</code> for deployment</sub></td>
			<td>
				<ul>
					<li>Restores reading order by layout blocks, and figures are cropped and saved automatically</li>
					<li>Tables keep their structure, and formulas are recognized as LaTeX and rendered as math formulas</li>
					<li>Digital papers still follow the original exact layout, while scanned documents are restored from recognition results</li>
				</ul>
			</td>
			<td>Works for both digital and scanned papers, with strong layout structure reconstruction</td>
		</tr>
		<tr>
			<td align="center"><strong>🔍 Unlimited-OCR</strong><br><sub>Unlimited-OCR inference service / official API</sub></td>
			<td>See <code>services/unlimited_ocr_service</code> for local service deployment; automatically switches to the official API when no local deployment is found<br><sub>The API requires creating an app on the Baidu AI Cloud platform and configuring <code>unlimited_ocr_online_api_key</code> and <code>unlimited_ocr_online_secret_key</code> in <code>config.json</code></sub></td>
			<td>
				<ul>
					<li>The Unlimited-OCR model performs layout analysis and detection / recognition of text, figures, and tables</li>
					<li>Recognized page by page, covering text, images, and tables</li>
				</ul>
			</td>
			<td>OCR recognition for scanned papers; supports calling the Unlimited-OCR 2 official API</td>
		</tr>
	</tbody>
</table>

## MongoDB Data Storage

Paper data is preferentially stored in MongoDB (see `services/mongo_configuration/` for deployment). By default it only listens on localhost, so only apps on this machine can connect, which is more suitable for personal use or small labs.

Stored content:

- **Papers and reading** — paper metadata, ownership, sharing, table of contents and reading status; reading progress is saved independently per “paper × user”;
- **Layout data and figures** — parsed per-page layout, per-language translations and paper figures; they are not lost after restarting, rebuilding containers, or switching machines;
- **Annotations and verification** — highlights, notes, selected-sentence translations and reference verification results; the same sentence is not translated twice;
- **Accounts and sessions** — login accounts (passwords stored as salted hashes), login sessions (expired ones are cleaned up automatically), and each account's own preferences and up to three sets of LLM settings.

Some legacy collections are kept for compatible reads or upgrade migration. Data is isolated by account: each account can only see and operate papers it uploaded or was granted sharing permission for.

The app still works when the database is not started: it automatically falls back to local file storage and shows a notice on the page. Click "Retry connection" to switch back to the database without restarting the service.

## Agent Communication Module

Redis stores the messages and the data passed between parties, and Redis Streams carry the messages. External agents hold a transfer key and send messages through the communication app to the tardigrade reader agent, which then retrieves the papers and notes of the corresponding account.
The communication module requires a MongoDB deployment (`services/mongo_configuration`), since the transfer keys are stored there.
See `services/agent_comm_service` for deployment; the module design and its stress tests are documented in [agent-comm-service/README.md](./services/agent_comm_service/README.md).

To communicate with the built-in tardigrade agent from other agent products, a skill must be configured; see `opencode-sample` for an example.

<table>
    <tr>
        <td align="center"><img src="./function_display/agent_comm_export.png" width=400px></td>
        <td align="center"><img src="./function_display/agent_comm.png" width=400px></td>
    </tr>
</table>

## LLM Settings
The LLM settings provide presets for <img src="./paper-trans-to-html/frontend/logo/provider/openai-white.svg"> `OpenAI`, <img src="./paper-trans-to-html/frontend/logo/provider/anthropic-white.svg"> `Anthropic`, <img src="./paper-trans-to-html/frontend/logo/provider/deepseek-color.svg"> `Deepseek`, <img src="./paper-trans-to-html/frontend/logo/provider/grok-white.svg"> `Grok`, <img src="./paper-trans-to-html/frontend/logo/provider/qwen-color.svg"> `Qwen`, <img src="./paper-trans-to-html/frontend/logo/provider/google-color.svg"> `Google`, and `local self-hosted mode`.
> In practice there is no fixed base URL and any can be chosen; only up to 3 settings can be saved.

## Assisted Reading Sessions and LLM TOC Extraction

The context engineering of assisted-reading sessions uses a fixed context plus on-demand loading of paper body paragraphs. The fixed context means the paper's table of contents + notes + organized note content; the agent loads the relevant paper paragraphs on demand according to the user's question, reducing token consumption. In addition, elements on the paper page can be selected and added to the assisted-reading session context.

LLM TOC extraction is merged into an agent skill and is extracted by inputting 10 pages at a time, avoiding feeding ultra-long documents and accommodating locally deployed models with short context windows.

## Features

### 1. Multi-user and settings

<table>
	<tr>
		<td align="center"><img src="./function_display/1.log-in-switch-out.gif" width=400px></td>
		<td align="center"><img src="./function_display/2.config.gif" width=400px></td>
	</tr>
</table>

### 3. Paper loading and deletion, annotation, notes, and translation

<table>
	<tr>
		<td align="center"><img src="./function_display/3.paper-load-del.gif" width=400px></td>
		<td align="center"><img src="./function_display/4.highlight-mark-translate.gif" width=400px></td>
	</tr>
</table>

### 4. Note organization and AI assistance, note sharing

<table>
	<tr>
		<td align="center"><img src="./function_display/5.note-ai-assitant.gif" width=400px></td>
		<td align="center"><img src="./function_display/6.note-share.gif" width=400px></td>
	</tr>
</table>

### 5. Note and content locating, adding notes

<table>
	<tr>
		<td align="center"><img src="./function_display/7.agent-location.gif" width=400px></td>
		<td align="center"><img src="./function_display/8.agent-write-notes.gif" width=400px></td>
	</tr>
</table>

### 6. Note export (image export example)

Exporting note images with the Agent requires starting the sandbox container `services/draw_sandbox_service`.

<table>
	<tr>
		<td align="center"><img src="./function_display/note-out.png" height=240px></td>
		<td align="center"><img src="./function_display/note-out-agent.png" height=240px></td>
		<td align="center"><img src="./function_display/note-out-mecha.png" height=240px></td>
	</tr>
</table>

## TODO

- [x] ~~Formula parsing optimization: ghosting and missing issues~~
- [x] ~~Image display: ghosting and missing subfigure captions~~
- [x] ~~pymupdf local parsing optimization~~
- [x] ~~Implement unlimited ocr parsing and rendering path~~
- [x] ~~Citation link display optimization~~
- [x] ~~unlimited-ocr parsing backend optimization~~
- [x] ~~Note export feature~~
- [x] ~~Agent communication module design~~
- [x] ~~Agent feature optimization~~
- [x] ~~Internal code optimization of the app~~
- [ ] Note import feature

<!-- https://github.com/MarcYugo/tardigrade-paper-reader -->
