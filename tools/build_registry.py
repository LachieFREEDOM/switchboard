import sys
"""Writes registry.json. Edit this file (not the JSON) and re-run: python3 tools/build_registry.py
Entries describe CLIs and skills a typical host may have; trim to what you actually run."""
import json, os
SUB, FREE, MET = "subscription", "free", "metered"
CLAUDE_DOCS = ["claude"]
E = []
def add(name, type, runs_on, cost, strengths, when, **kw):
    d = {"name": name, "type": type, "runs_on": runs_on, "cost_class": cost, "strengths": strengths, "when_to_use": when,
         "available": kw.pop("available", True)}
    d.update(kw); E.append(d)

# ---- CLI backends (box) ----
add("cursor_cloud", "cli", "Cursor cloud VM, launched via the coordinating agent (built-in cloud-agent tool; no key on the host)", SUB, "repo coding on a GitHub remote, PR-ready branches", "coding job with --repo; returned as awaiting_dispatch kind cursor_cloud for the coordinating agent to launch; composer-2 normal effort, 45 min / 25M tokens", backend="cursor_cloud", kinds=["coding"], via="Coordinator")
add("codex", "cli", "host", SUB, "solid coding + research generalist, sandboxed workspace-write, live web search; Daybreak Blue cyber model in a read-only sandbox", "default first CLI for coding/research; --kind security for defensive security analysis", backend="codex", kinds=["coding", "research", "long_context", "file", "security"])
add("claude", "cli", "host", SUB, "best for documents (docx/xlsx/pptx/pdf), careful reasoning, review, plugins + Google MCPs", "office documents, reviews, writing, design/marketing/ops playbooks", backend="claude", kinds=["coding", "research", "long_context", "file"])
add("grok", "cli", "host", SUB, "fast, live web search, current events", "current events, quick coding, web-heavy lookups", backend="grok", kinds=["coding", "research", "long_context"],
    keywords=["latest", "breaking", "today", "this week", "current events", "news", "trending"])
add("cursor_cli", "cli", "host", SUB, "Cursor agent locally, built-in review/security-review skills", "local coding fallback; code review", backend="cursor_cli", kinds=["coding"])
add("agy", "cli", "host", SUB, "Gemini long context (Google AI Pro), multimodal", "very long inputs, whole-repo/whole-doc reading", backend="agy", kinds=["long_context", "research", "coding"],
    keywords=["entire codebase", "whole repo", "long document", "hundreds of pages", "1m tokens", "very long", "transcript"])
add("script", "cli", "host", FREE, "deterministic shell command, no AI", "file jobs where a command does the work (--cmd)", backend="script", kinds=["file"])

# ---- Agents and harnesses live in agents.json (one entry each; merged at load time) ----

# ---- Skills / plugins / MCPs usable by box CLIs ----
def skill(name, backends, kw, inject, strengths, type="skill", cost=SUB, **k):
    add(name, type, "host (" + ",".join(backends) + ")", cost, strengths, "prompt mentions: " + ", ".join(kw[:6]), for_backends=backends, keywords=kw, inject=inject, **k)
skill("claude:docx", CLAUDE_DOCS, ["docx", "word document", "word doc", ".docx", "memo document"], "Use the `docx` skill to create/edit the Word document.", "Word files")
skill("claude:xlsx", CLAUDE_DOCS, ["xlsx", "excel", "spreadsheet", "workbook", ".xlsx"], "Use the `xlsx` skill for the spreadsheet (formulas, formatting).", "Excel files")
skill("claude:pptx", CLAUDE_DOCS, ["pptx", "powerpoint", "slide deck", "slides", "presentation"], "Use the `pptx` skill to build the deck.", "PowerPoint")
skill("claude:pdf", CLAUDE_DOCS, ["pdf", "fill form", "merge pdf", "extract from pdf"], "Use the `pdf` skill for PDF reading/creation.", "PDF")
skill("claude:deep-research", CLAUDE_DOCS, ["deep research", "research report", "multi-source", "comprehensive"], "Use the `deep-research` skill; cite sources.", "multi-step web research")
skill("claude:mcp-builder", CLAUDE_DOCS, ["mcp server", "build an mcp", "model context protocol"], "Use the `mcp-builder` skill.", "building MCP servers")
skill("claude:skill-creator", CLAUDE_DOCS, ["write a skill", "create a skill", "skill.md"], "Use the `skill-creator` skill.", "authoring skills")
skill("claude:web-artifacts-builder", CLAUDE_DOCS, ["landing page", "html artifact", "react artifact", "web artifact"], "Use the `web-artifacts-builder` skill.", "single-page web artifacts")
skill("claude:canvas-design", CLAUDE_DOCS, ["poster", "visual design", "graphic"], "Use the `canvas-design` skill.", "static visual design")
skill("claude:engineering-plugin", CLAUDE_DOCS, ["code review", "debug", "architecture", "system design", "testing strategy", "tech debt", "incident", "postmortem", "deploy checklist"],
      "Use the engineering plugin skills that fit (code-review, debug, architecture, system-design, testing-strategy, tech-debt, incident-response).", "engineering playbooks", type="plugin")
skill("claude:marketing-plugin", CLAUDE_DOCS, ["seo", "campaign", "competitive brief", "email sequence", "marketing", "content plan", "brand review"],
      "Use the marketing plugin skills that fit (seo-audit, competitive-brief, campaign-plan, content-creation, email-sequence).", "marketing playbooks", type="plugin")
skill("claude:design-plugin", CLAUDE_DOCS, ["ux", "ux copy", "accessibility", "design critique", "user research", "design system"],
      "Use the design plugin skills that fit (ux-copy, accessibility-review, design-critique, user-research, design-system).", "design playbooks", type="plugin")
skill("claude:operations-plugin", CLAUDE_DOCS, ["runbook", "risk assessment", "process doc", "vendor review", "status report", "change request", "compliance"],
      "Use the operations plugin skills that fit (runbook, risk assessment, process-doc, vendor-review, status-report).", "ops playbooks", type="plugin")
skill("claude:google-drive-mcp", CLAUDE_DOCS, ["google drive", "google doc", "drive folder", "gdoc"], "Use the claude.ai Google Drive MCP (read-only unless the task says otherwise).", "Drive access", type="mcp")
skill("claude:gmail-mcp", CLAUDE_DOCS, ["gmail", "inbox", "email thread"], "Use the claude.ai Gmail MCP read-only. Never send email.", "mail read", type="mcp")
skill("claude:calendar-mcp", CLAUDE_DOCS, ["calendar", "meeting times", "schedule"], "Use the claude.ai Google Calendar MCP read-only.", "calendar read", type="mcp")
skill("claude:canva-mcp", CLAUDE_DOCS, ["canva"], "Use the claude.ai Canva MCP.", "Canva designs", type="mcp")
skill("claude:tldraw-mcp", CLAUDE_DOCS, ["diagram", "whiteboard", "tldraw", "flowchart"], "Use the claude.ai tldraw MCP for the diagram.", "diagrams", type="mcp")
skill("codex:github-plugin", ["codex"], ["github", "pull request", "github issue", "ci status"], "Use the GitHub plugin for repo/PR/issue context (read-only unless told).", "GitHub", type="plugin")
skill("codex:google-workspace-plugins", ["codex"], ["google drive", "gmail", "google calendar", "contacts"], "Use the Gmail/Drive/Calendar/Contacts plugins read-only.", "Google Workspace", type="plugin")
skill("codex:sites-pages-plugins", ["codex"], ["website", "static site", "web page"], "Use the Sites/Pages plugins if publishing a page is in scope.", "sites", type="plugin")
skill("cursor:review-skills", ["cursor_cli"], ["code review", "security review", "review this pr", "split into prs"], "Use the built-in review / review-security / split-to-prs skills.", "reviews")
skill("agy:automation", ["agy"], ["automate", "automation", "browser automation"], "Use the built-in automation skill.", "automation")
skill("grok:web-search", ["grok"], ["latest", "news", "today", "this week", "current", "trending"], "Use built-in web search; give dated sources.", "live web search", type="tool")

# Compound Engineering (EveryInc/compound-engineering-plugin) - claude + codex
CE_KW = ["plan this", "implementation plan", "brainstorm", "code review", "refactor", "feature", "debug", "simplify", "ideate", "compound", "pr feedback", "worktree"]
skill("ce", ["claude", "codex"], CE_KW,
      "Use the Compound Engineering skills that fit: ce-plan before building, ce-work to implement, ce-code-review / ce-debug / ce-simplify-code as needed, ce-compound to record learnings. Do not push or open PRs unless the task says so.",
      "structured plan -> work -> review -> compound loop", type="plugin", notes="claude plugin + codex plugin")

# Independent-verifier lane: a probe-verify job is an ordinary research job on the CLI
# subscriptions; the keyword "probe-verify" (or falsify/fact-check wording) injects the verifier method. No bot, no bridge.
PV_BACKENDS = ["claude", "codex", "grok"]
skill("probe-verify", PV_BACKENDS, ["probe-verify", "falsify", "falsification", "independent verification", "independent verifier", "fact-check", "fact check", "verify this claim"],
      "Act as the independent verifier (probe-verify): follow this method. Test the claim against dated primary sources, "
      "mark anything you cannot check as UNVERIFIED, separate observation / inference / opinion, give the strongest alternative, what the evidence favours "
      "and your confidence, and rank issues by consequence; report a claim that holds as holding. Read-only: no sends, posts, spend, logins or changes to external systems.",
      "independent falsification of a claim, plan, brief, estimate or code assertion", notes="submit with --label probe-verify")

# ---- Host tools (any CLI can shell out) ----
ALL = ["codex", "claude", "grok", "cursor_cli", "agy"]
skill("tool:tavily", ALL, ["search the web", "web search", "sources", "find articles", "extract", "crawl"], "For web search/extract you may run `tvly search \"<q>\"` / `tvly extract <url>` (Tavily free tier; keep calls few).", "web search/extract CLI", type="tool", cost=FREE, notes="free tier, credit-capped; signed in (~/.tavily)")
skill("tool:yt-dlp", ALL, ["youtube", "video transcript", "subtitles"], "For YouTube use `yt-dlp --skip-download --write-auto-subs <url>`.", "YouTube metadata/subtitles", type="tool", cost=FREE)
skill("tool:pdftotext", ALL, ["pdf", "extract text"], "Extract PDF text with `pdftotext -layout file.pdf -` before reasoning.", "PDF text", type="tool", cost=FREE)
skill("tool:ffmpeg", ALL, ["audio", "video", "convert", "transcode"], "Use `ffmpeg` for media conversion.", "media", type="tool", cost=FREE)

doc = {"version": 1, "generated": "example", "entries": E}
if "--stdout" in sys.argv:
    print(json.dumps(doc))
else:
    with open(os.path.join(os.path.dirname(__file__), "..", "registry.json"), "w") as f:
        json.dump(doc, f, indent=1)
    print(len(E), "entries")
