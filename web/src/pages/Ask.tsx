import { useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import { api, ApiError } from "../api";
import { loadProfile } from "../profile";
import type { AskResult } from "../types";

const AGENT_NAMES: Record<AskResult["agent"], string> = {
  sql: "the data agent (read-only SQL)",
  fit: "the job-fit agent",
  router: "the router, which needs one more detail",
};

const EXAMPLES = [
  "Which companies have the most open data engineering jobs?",
  "What does Ramp pay engineers in its wage filings?",
  "Which companies file for the most software engineers?",
  "Should I apply to the Data Engineer role at Ramp?",
];

export default function Ask() {
  const [question, setQuestion] = useState("");
  const [asked, setAsked] = useState("");
  const [result, setResult] = useState<AskResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function ask(q: string) {
    const text = q.trim();
    if (text.length < 3 || busy) return;
    setBusy(true);
    setError(null);
    setResult(null);
    setAsked(text);
    try {
      setResult(await api.ask(text, loadProfile()));
    } catch (e) {
      setError(
        e instanceof ApiError && e.status === 429
          ? "Today's question limit is used up. It resets at midnight UTC."
          : `The assistant didn't answer: ${e instanceof Error ? e.message : String(e)}`,
      );
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="ask-title">
      <h2 id="ask-title" className="lede">Ask the data a question.</h2>
      <p className="sub">
        A router sends each question to one of two Claude agents: a data agent that answers from
        the same tables with read-only SQL checked before it runs, or a job-fit agent that checks
        one posting against the skills from "Match my resume" (your resume stays in your
        browser). They can look things up but can't change anything. Limited to 30 questions a
        day.
      </p>

      <form
        className="ask"
        onSubmit={(e) => {
          e.preventDefault();
          void ask(question);
        }}
      >
        <label htmlFor="question" className="visually-hidden">
          Your question
        </label>
        <textarea
          id="question"
          rows={2}
          maxLength={4000}
          value={question}
          placeholder="Ask about the market, or paste a job posting to check your fit"
          onChange={(e) => setQuestion(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              void ask(question);
            }
          }}
        />
        <button type="submit" disabled={busy || question.trim().length < 3}>
          {busy ? "Asking…" : "Ask"}
        </button>
      </form>

      <div className="examples" aria-label="Example questions">
        {EXAMPLES.map((q) => (
          <button
            key={q}
            type="button"
            onClick={() => {
              setQuestion(q);
              void ask(q);
            }}
            disabled={busy}
          >
            {q}
          </button>
        ))}
      </div>

      <div aria-live="polite">
        {busy && <p className="status">Looking it up: routing the question to the right agent.</p>}
        {error && (
          <p className="status status-error" role="alert">
            {error}
          </p>
        )}
        {result && (
          <article className="answer">
            <p className="answer-q">{asked}</p>
            <Markdown
              remarkPlugins={[remarkGfm]}
              components={{
                a: ({ href, children }) => (
                  <a href={href} target="_blank" rel="noreferrer">
                    {children}
                  </a>
                ),
              }}
            >
              {result.answer}
            </Markdown>
            {result.fit && (
              <p className={`verdict verdict-${result.fit.verdict.toLowerCase()}`}>
                {result.fit.verdict}
                {result.fit.match_score !== null && ` · ${result.fit.match_score}% skill match`}
              </p>
            )}
            <p className="answer-meta">
              Answered by {AGENT_NAMES[result.agent] ?? "the assistant"} ({result.model}) in{" "}
              {result.seconds.toFixed(1)} s
              {result.tools.length ? `, using ${[...new Set(result.tools)].join(" and ")}` : ""}.
              {result.questions_left_today !== null &&
                ` ${result.questions_left_today} questions left today.`}
            </p>
          </article>
        )}
      </div>
    </section>
  );
}
