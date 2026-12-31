# AI-Hub

Read `SPEC.md` first. It says what to build and in what order. How to build it is up to you, unless a rule below says otherwise.

These are instructions for building the hub itself. The hub's own code will enforce similar rules later, but until then you follow them yourself.

## Directories

The front end and back end live in separate directories:

```
AI-Hub/
├── AGENTS.md
├── SPEC.md
├── frontend/   GPT
└── backend/    Claude
```

They connect only through the API contract in `frontend/API.md`. Neither imports the other's code.

## Roles

| Agent | Job | Writes |
| --- | --- | --- |
| **GPT** | Plan each stage, build the front end | `frontend/` |
| **Claude** | Build the back end, tests and deployment | `backend/`, plus shared root files such as `.gitignore` |
| **Gemini** | Research, critique plans, audit changes | Nothing; reply in text |

## Each stage

1. GPT plans the stage and writes the API contract in `frontend/API.md`.
2. Gemini critiques the plan. Jason approves it.
3. Claude builds the back end, then GPT builds the front end.
4. Gemini audits the diff and test results. Bugs go back to that layer's owner.
5. Jason reviews and merges.

## Rules

- One agent writes at a time. Start from a clean Git tree and commit when you finish.
- Stay in your layer. To cross it, give the reason and get the other two agents to agree.
- Run the tests before you say something works.
- Only Jason changes `SPEC.md` and this file. If something in them is wrong or unclear, ask.
- Never read, print or commit logins, tokens or keys. Don't add API keys.
- Don't touch anything outside this directory without asking. This Pi also stores personal files.
- When the hub calls a CLI for LLM Chat, run it from an empty directory. Keep network repos outside this one. Otherwise these instructions load there too.

Everything else is your call: libraries, layout inside each directory, naming, visual style and tests. Prefer the simplest thing that meets the spec.
