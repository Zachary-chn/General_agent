"use client";
import { useState, useEffect, useRef } from "react";

async function api(path, body) {
  const form = body instanceof FormData;
  const r = await fetch(
    "/api" + path,
    body === undefined
      ? { cache: "no-store" }
      : {
          method: "POST",
          headers: form ? {} : { "Content-Type": "application/json" },
          body: form ? body : JSON.stringify(body),
        },
  );
  if (!r.ok)
    throw Error(
      String((await r.json().catch(() => ({}))).detail || "服务连接失败"),
    );
  return r.json();
}
const labels = {
  queued: "等待中",
  running: "执行中",
  cancelled: "已取消",
  failed: "执行失败",
  succeeded: "已完成",
  interrupted: "已中断",
  timeout: "超时",
  rejected: "队列已满",
};
const active = (r) => ["queued", "running"].includes(r?.status);
function Mark() {
  return (
    <svg
      viewBox="0 0 40 40"
      width="36"
      fill="none"
      stroke="currentColor"
      strokeWidth="4"
    >
      <path d="M4 31V11a6 6 0 016-6h11a6 6 0 010 12H10m7 7h13a6 6 0 000-12M17 24l12 12" />
    </svg>
  );
}
export default function Page() {
  const [threads, setThreads] = useState([]),
    [tid, select] = useState(""),
    [runs, setRuns] = useState([]);
  const [trace, events] = useState([]),
    [files, list] = useState([]),
    [text, edit] = useState("");
  const [model, setModel] = useState("连接中"),
    [error, alert] = useState(""),
    [busy, lock] = useState(false);
  const [focus, inspect] = useState(""),
    [refresh, tick] = useState(0);
  const end = useRef(null);
  const last = runs.at(-1);
  const rid = focus || last?.id;
  const reload = () => tick((v) => v + 1);
  useEffect(() => {
    api("/threads")
      .then(setThreads)
      .catch((e) => alert(e.message));
    api("/metrics")
      .then((m) => setModel(m.model))
      .catch(() => setModel("服务离线"));
  }, []);
  useEffect(() => {
    if (!tid) return;
    let ignore = false;
    Promise.all(["runs", "files"].map((p) => api("/threads/" + tid + "/" + p)))
      .then(([r, f]) => {
        if (!ignore) {
          setRuns(r);
          list(f);
        }
      })
      .catch((e) => alert(e.message));
    return () => {
      ignore = true;
    };
  }, [tid, refresh]);
  useEffect(() => {
    events([]);
    if (!rid) return;
    const source = new EventSource("/api/runs/" + rid + "/events");
    source.onmessage = (e) => events((t) => [...t, JSON.parse(e.data)]);
    source.addEventListener("end", () => {
      source.close();
      reload();
    });
    return () => source.close();
  }, [rid, runs.find((r) => r.id === rid)?.attempt]);
  useEffect(() => {
    end.current?.scrollIntoView({ block: "nearest" });
  }, [runs.length, last?.status]);
  function change(id) {
    select(id);
    setRuns([]);
    list([]);
    edit("");
    inspect("");
    alert("");
    reload();
  }
  async function perform(fn) {
    if (busy) return;
    lock(true);
    alert("");
    try {
      await fn();
    } catch (e) {
      alert(e.message);
    } finally {
      lock(false);
    }
  }
  async function thread(title) {
    if (tid) return tid;
    const t = await api("/threads", { title: title.slice(0, 36) });
    setThreads((old) => [t, ...old]);
    select(t.id);
    return t.id;
  }
  function send() {
    if (!text.trim() || active(last)) return;
    perform(async () => {
      const id = await thread(text.trim());
      const r = await api("/threads/" + id + "/runs", { prompt: text.trim() });
      inspect("");
      setRuns((old) => [...old, r]);
      edit("");
      reload();
    });
  }
  const sample =
    model === "offline"
      ? [
          "/write notes.txt Hello Relay",
          "/parallel /list | /read notes.txt",
          "记住：语言=中文",
        ]
      : [
          "检查已上传的 CSV 文件",
          "请并行分析目录里的文件",
          "汇总结果并写入报告",
        ];
  const visible = trace.filter((t) =>
    [
      "child",
      "model",
      "tool_start",
      "offload",
      "resume",
      "mcp",
      "status",
      "context",
    ].includes(t.kind),
  );
  return (
    <main>
      <nav>
        <div className="brand">
          <Mark />
          Relay
        </div>
        <button className="new" disabled={busy} onClick={() => change("")}>
          ＋　新建会话
        </button>
        <small>会话记录</small>
        <section>
          {threads.map((t) => (
            <button
              disabled={busy}
              key={t.id}
              className={t.id === tid ? "sel" : ""}
              onClick={() => change(t.id)}
            >
              {t.title}
            </button>
          ))}
        </section>
        <footer>●　{model}</footer>
      </nav>
      <article>
        <header>
          {threads.find((t) => t.id === tid)?.title || "新会话"}
          <span>Agent 工作台</span>
        </header>
        <section className="chat">
          {!runs.length && (
            <div className="hero">
              <div className="stamp">
                <Mark />
              </div>
              <h1>今天要完成什么任务？</h1>
              <p>
                {model === "offline"
                  ? "当前为离线命令模式，可直接试用文件和并行任务。"
                  : "上传工作文件，或描述任务与交付要求。"}
              </p>
              {sample.map((s) => (
                <button key={s} onClick={() => edit(s)}>
                  {s}　↗
                </button>
              ))}
            </div>
          )}
          {runs.map((r) => (
            <div key={r.id} className="turn">
              <div className="question">{r.prompt}</div>
              <button onClick={() => inspect(r.id)} className="state">
                ◈　Relay　·　{labels[r.status]}　↗
              </button>
              <div className="answer">{r.result}</div>
              {last?.id === r.id && !active(r) && r.status !== "succeeded" && (
                <button
                  className="retry"
                  onClick={() =>
                    perform(async () => {
                      await api("/runs/" + r.id + "/resume", {});
                      inspect("");
                      reload();
                    })
                  }
                >
                  从检查点恢复
                </button>
              )}
            </div>
          ))}
          <div ref={end} />
        </section>
        <div className="bottom">
          {error && <p role="alert">{error}</p>}
          <div className="input">
            <textarea
              value={text}
              onChange={(e) => edit(e.target.value)}
              onKeyDown={(e) => {
                if (
                  e.key === "Enter" &&
                  !e.shiftKey &&
                  !e.nativeEvent.isComposing
                ) {
                  e.preventDefault();
                  send();
                }
              }}
              placeholder="输入任务，Shift + Enter 换行"
            />
            <div>
              <label>
                ＋　上传文件
                <input
                  type="file"
                  disabled={busy || active(last)}
                  onChange={(e) => {
                    const file = e.target.files[0];
                    e.target.value = "";
                    if (file)
                      perform(async () => {
                        const id = await thread(file.name);
                        const body = new FormData();
                        body.append("file", file);
                        await api("/threads/" + id + "/files", body);
                        reload();
                      });
                  }}
                />
              </label>
              {active(last) ? (
                <button
                  disabled={busy}
                  onClick={() =>
                    perform(async () => {
                      await api("/runs/" + last.id + "/cancel", {});
                      reload();
                    })
                  }
                >
                  ■ 停止
                </button>
              ) : (
                <button disabled={busy || !text.trim()} onClick={send}>
                  发送 ↑
                </button>
              )}
            </div>
          </div>
        </div>
      </article>
      <aside>
        <header>
          执行轨迹 <span>{visible.length} 条</span>
        </header>
        <section>
          {!visible.length && (
            <p>任务开始后，工具调用和子任务状态会显示在这里。</p>
          )}
          {visible.map(({ seq, kind, payload: p, at }) => (
            <div key={seq} className="event">
              <small>
                {new Date(at * 1000).toLocaleTimeString()}{" "}
                {p.branch?.slice(0, 5)}
              </small>
              {kind === "status"
                ? labels[p.status]
                : kind === "child"
                  ? "子任务 " + p.child.slice(0, 5) + " · " + labels[p.status]
                  : kind === "model"
                    ? "模型响应 " + (p.usage?.total_tokens || "")
                    : kind === "context"
                      ? "检索到 " + p.matches + " 条记忆"
                      : p.name || p.file || p.server || "恢复执行"}
              {p.instruction && <p>{p.instruction}</p>}
            </div>
          ))}
        </section>
        <header>
          会话文件 <span>{files.length}</span>
        </header>
        <section className="files">
          {!files.length && <p>暂无文件</p>}
          {files.map((f) => (
            <a
              key={f}
              href={"/api/threads/" + tid + "/files/" + encodeURIComponent(f)}
              download
            >
              ↓　{f}
            </a>
          ))}
        </section>
      </aside>
    </main>
  );
}
