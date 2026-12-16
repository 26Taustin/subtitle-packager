"use strict";
const $ = (id) => document.getElementById(id);
const fragment = new URLSearchParams(location.hash.slice(1));
let token = fragment.get("token") || sessionStorage.getItem("studio-token") || "";
if (token) sessionStorage.setItem("studio-token", token);
history.replaceState(null, "", "/");
let files = [], running = false, importing = false, boot = null, pollTimer = null, exiting = false;
const knownLanguages = new Set(["ja", "es", "ko", "en", "zh-tw"]);
const glossaryKeys = ["source", "ja", "es", "ko", "en", "zh-TW"];

async function api(path, body) {
  const options = {headers: {"X-Studio-Token": token}};
  if (body !== undefined) {
    options.method = "POST";
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch("/api/" + path, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "本地请求失败。");
  return data;
}
function notice(message = "") {
  $("notice").textContent = message;
  $("notice").hidden = !message;
}
function updateControls() {
  const anySelected = document.querySelector("#file-list input:checked");
  const anyLanguage = document.querySelector("#languages input:checked");
  $("start-button").disabled = running || importing || !anySelected || !anyLanguage;
  for (const id of ["pick-file", "pick-folder", "browser-files", "settings-button", "select-all", "destination"]) {
    $(id).disabled = running || importing;
  }
  document.querySelectorAll("#file-list input, #languages input").forEach(input => input.disabled = running || importing);
  $("cancel-button").hidden = !running;
}
function setFiles(imported) {
  if (!imported.length) return;
  files = imported;
  $("file-list").replaceChildren();
  const isSource = (file) => !knownLanguages.has(file.name.replace(/\.(srt|vtt)$/i, "").toLowerCase());
  const defaults = files.filter(isSource);
  files.forEach((file, index) => {
    const row = document.createElement("label"); row.className = "file-row";
    const input = document.createElement("input"); input.type = "checkbox"; input.value = file.id;
    input.checked = defaults.length ? isSource(file) : index === 0;
    input.addEventListener("change", updateControls);
    const name = document.createElement("span"); name.textContent = file.display_path; name.title = file.display_path;
    const detail = document.createElement("small"); detail.textContent = `${file.cue_count} 条${isSource(file) ? "" : " · 已有译文"}`;
    row.append(input, name, detail); $("file-list").append(row);
  });
  $("file-count").textContent = `已导入 ${files.length} 个字幕文件`;
  $("file-panel").hidden = false;
  if (files.some(file => !file.native)) $("destination").value = "workspace";
  updateControls();
}
async function importAction(action) {
  if (running || importing) return;
  importing = true; updateControls(); notice("正在读取字幕…");
  try { setFiles((await action()).files); notice(); }
  catch (error) { notice(error.message); }
  finally { importing = false; updateControls(); }
}
async function encodeFile(file, relativePath) {
  if (file.size > 2 * 1024 * 1024) throw new Error(`${file.name} 超过 2 MiB。`);
  const data = await new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(new Error("文件读取失败。"));
    reader.readAsDataURL(file);
  });
  return {name: file.name, relative_path: relativePath || file.webkitRelativePath || file.name, data};
}
async function uploadEntries(entries) {
  const subtitles = entries.filter(entry => /\.(srt|vtt)$/i.test(entry.file.name));
  if (!subtitles.length) throw new Error("没有找到 SRT / VTT 字幕。视频文件不会上传。");
  if (subtitles.length > 100) throw new Error("一次最多导入 100 个字幕文件。");
  if (subtitles.reduce((sum, e) => sum + e.file.size, 0) > 23 * 1024 * 1024) throw new Error("一次导入总量过大，请分次选择。");
  const payload = [];
  for (const entry of subtitles) payload.push(await encodeFile(entry.file, entry.path));
  return api("import", {files: payload});
}
async function walkEntry(entry, prefix, collection, budget) {
  if (++budget.visited > 10000) throw new Error("目录过大，请只选择具体作品文件夹。");
  if (entry.isFile) {
    if (!/\.(srt|vtt)$/i.test(entry.name)) return;
    const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
    collection.push({file, path: prefix + file.name});
    if (collection.length > 100) throw new Error("一次最多导入 100 个字幕文件。");
  } else if (entry.isDirectory) {
    const reader = entry.createReader();
    while (true) {
      const children = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
      if (!children.length) break;
      for (const child of children) await walkEntry(child, prefix + entry.name + "/", collection, budget);
    }
  }
}
$("pick-file").addEventListener("click", event => {event.stopPropagation(); importAction(() => api("pick", {mode: "file"}));});
$("pick-folder").addEventListener("click", event => {event.stopPropagation(); importAction(() => api("pick", {mode: "folder"}));});
$("browser-files").addEventListener("change", event => {
  const entries = Array.from(event.target.files, file => ({file}));
  importAction(() => uploadEntries(entries)); event.target.value = "";
});
$("drop-zone").addEventListener("keydown", event => {
  if (event.target === $("drop-zone") && ["Enter", " "].includes(event.key)) {event.preventDefault(); $("pick-file").click();}
});
for (const type of ["dragenter", "dragover"]) $("drop-zone").addEventListener(type, event => {event.preventDefault(); if (!running) $("drop-zone").classList.add("dragging");});
$("drop-zone").addEventListener("dragleave", () => $("drop-zone").classList.remove("dragging"));
document.addEventListener("dragover", event => event.preventDefault());
document.addEventListener("drop", event => event.preventDefault());
$("drop-zone").addEventListener("drop", event => {
  event.preventDefault(); $("drop-zone").classList.remove("dragging");
  // Capture handles synchronously: DataTransfer is protected after the event ends.
  const roots = Array.from(event.dataTransfer.items || [], item => item.webkitGetAsEntry?.()).filter(Boolean);
  const fallback = Array.from(event.dataTransfer.files, file => ({file}));
  importAction(async () => {
    if (!roots.length) return uploadEntries(fallback);
    const entries = [], budget = {visited: 0};
    for (const root of roots) await walkEntry(root, "", entries, budget);
    return uploadEntries(entries);
  });
});
$("select-all").addEventListener("click", () => {
  document.querySelectorAll("#file-list input").forEach(input => {
    const file = files.find(file => file.id === input.value);
    input.checked = !knownLanguages.has(file.name.replace(/\.(srt|vtt)$/i, "").toLowerCase());
  }); updateControls();
});
$("languages").addEventListener("change", updateControls);

function renderStatus(job) {
  running = job.state === "running";
  $("progress-panel").hidden = job.state === "idle";
  $("progress-title").textContent = job.current;
  $("progress-count").textContent = `${job.done} / ${job.total} 条`;
  $("progress").max = job.total || 1; $("progress").value = job.done;
  $("progress-note").textContent = job.state === "done" ? "ZIP 完整性、大小与 SHA-256 已校验" : "逐批保存；停止后可使用相同字幕继续";
  $("logs").textContent = job.logs.join("\n");
  $("results").replaceChildren();
  job.results.forEach(result => {const line = document.createElement("p"); line.textContent = "✓ " + result.path; $("results").append(line);});
  if (job.state === "error") notice(job.logs.at(-1));
  updateControls();
}
async function poll() {
  if (exiting) return;
  try {renderStatus(await api("status"));}
  catch {notice("与本地服务的连接中断。请重新双击 launch.pyw；已完成的翻译批次会保留。");}
  pollTimer = setTimeout(poll, 1500);
}
$("start-button").addEventListener("click", async () => {
  const file_ids = Array.from(document.querySelectorAll("#file-list input:checked"), el => el.value);
  const languages = Array.from(document.querySelectorAll("#languages input:checked"), el => el.value);
  running = true; updateControls(); notice();
  try {renderStatus(await api("start", {file_ids, languages, destination: $("destination").value}));}
  catch (error) {running = false; updateControls(); notice(error.message);}
});
$("cancel-button").addEventListener("click", async () => {
  try {await api("cancel", {}); notice("正在停止；API 的当前请求可能需要等待返回，已完成批次会保留。");}
  catch (error) {notice(error.message);}
});
$("open-output").addEventListener("click", async () => {try {await api("open-output", {});} catch (error) {notice(error.message);}});
$("exit-button").addEventListener("click", async () => {
  if (running && !confirm("停止当前任务并退出？已完成的批次会保留。")) return;
  try {await api("shutdown", {}); exiting = true; clearTimeout(pollTimer); notice("本地服务已退出，可以关闭窗口。"); window.close();}
  catch (error) {notice(error.message);}
});
window.addEventListener("pagehide", () => {
  if (running && !exiting) fetch("/api/cancel", {method: "POST", headers: {"Content-Type": "application/json", "X-Studio-Token": token}, body: "{}", keepalive: true}).catch(() => {});
});

function updateEngineHint() {
  const engine = $("engine").value;
  $("api-fields").hidden = engine !== "api";
  $("model-field").hidden = engine === "offline";
  $("settings-engine-hint").textContent = engine === "codex"
    ? `Codex ${boot?.codex_available ? "已在本机找到" : "尚未找到"}。需已有可用登录；仅请求翻译文本，不执行字幕中的指令。`
    : engine === "api" ? "兼容 /chat/completions 接口；自动在 Base URL 后补全路径。"
    : "读取源字幕同目录的 ja.srt / es.srt / ko.srt 等译文（或 .vtt）；不调用模型。每种语言只能保留一个对应文件。";
}
function addTerm(entry = {}) {
  const row = document.createElement("tr");
  glossaryKeys.forEach(key => {const cell = document.createElement("td"), input = document.createElement("input"); input.value = entry[key] || ""; input.dataset.key = key; input.maxLength = 200; input.setAttribute("aria-label", key === "source" ? "中文术语" : key + " 术语"); cell.append(input); row.append(cell);});
  const cell = document.createElement("td"), remove = document.createElement("button"); remove.type = "button"; remove.className = "quiet"; remove.textContent = "删除"; remove.addEventListener("click", () => row.remove()); cell.append(remove); row.append(cell); $("glossary-body").append(row);
}
function applyBootstrap(data) {
  boot = data;
  const labels = {codex: "本机 Codex CLI", api: "OpenAI 兼容 API", offline: "Offline Pack · 仅打包"};
  $("engine-label").textContent = labels[data.settings.engine];
  $("engine-hint").textContent = data.settings.engine === "offline" ? "不调用翻译模型，仅清洗并打包同目录已有译文。" : "按 40 条分批翻译，自动保留已完成批次。";
  $("start-button").replaceChildren(document.createTextNode(data.settings.engine === "offline" ? "校验并打包 ZIP ↗" : "一键翻译并打包 ZIP ↗"));
}
$("settings-button").addEventListener("click", () => {
  if (!boot) return;
  const settings = boot.settings;
  $("engine").value = settings.engine; $("base-url").value = settings.base_url; $("model").value = settings.model;
  $("api-key").value = ""; $("api-key").placeholder = settings.has_api_key ? "已保存 Key（留空保留）" : "请输入 API Key";
  $("clear-api-key").checked = false; $("settings-error").textContent = "";
  $("glossary-body").replaceChildren(); boot.glossary.forEach(addTerm); updateEngineHint(); $("settings-dialog").showModal();
});
$("engine").addEventListener("change", updateEngineHint);
$("close-settings").addEventListener("click", () => $("settings-dialog").close());
$("add-term").addEventListener("click", () => {addTerm(); $("glossary-body").lastElementChild.querySelector("input").focus();});
$("settings-form").addEventListener("submit", async event => {
  event.preventDefault();
  const submit = event.submitter; submit.disabled = true;
  const glossary = Array.from($("glossary-body").rows, row => Object.fromEntries(Array.from(row.querySelectorAll("input"), input => [input.dataset.key, input.value])));
  try {
    const settings = {engine: $("engine").value, base_url: $("base-url").value, api_key: $("api-key").value, model: $("model").value};
    applyBootstrap(await api("settings", {settings, glossary, clear_api_key: $("clear-api-key").checked}));
    $("api-key").value = ""; $("settings-dialog").close(); notice("设置与术语表已保存。");
  } catch (error) {$("settings-error").textContent = error.message;}
  finally {submit.disabled = false;}
});
(async () => {
  try {applyBootstrap(await api("bootstrap")); await poll();}
  catch (error) {notice(error.message);}
})();
