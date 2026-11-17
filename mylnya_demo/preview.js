const $ = (id) => document.getElementById(id);
const frame = $("widget");
const chat = $("chat");
const messages = $("messages");
const fonts = Array.from(document.head.querySelectorAll("link.preview-font"), link => link.outerHTML).join("");
let widget, frameState, cursor = 0, polling = false, rowsVisible = false;

async function api(path, body) {
  const response = await fetch("/api/" + path, body === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body)
  });
  return response.json();
}

function node(parent, tag, text, className) {
  const child = document.createElement(tag);
  child.textContent = text ?? "";
  if (className) child.className = className;
  parent.appendChild(child);
  return child;
}

function endOfChat() {
  chat.scrollTop = chat.scrollHeight;
}

function embed(state) {
  frameState = state;
  $("editing").hidden = !state.edit;
  $("editing").textContent = state.edit ? "Изменение заявки №" + state.edit +
    ". Текущая заявка будет заменена после подтверждения нового расчёта." : "";
  const json = (value) => JSON.stringify(value).replaceAll("<", "\\u003c");
  const bridge = `<script>
const parentOrigin = ${json(location.origin)};
window.TelegramWidget = {
  publicData: ${json(widget.public)},
  chatData: ${json(JSON.stringify(state))},
  colorScheme: "dark",
  ready() {},
  request(payload) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => finish(null), 15000);
      function receive(event) {
        if (event.source === parent && event.origin === parentOrigin && event.data?.type === "answer") {
          finish(event.data.answer);
        }
      }
      function finish(answer) {
        clearTimeout(timer);
        removeEventListener("message", receive);
        if (answer) resolve({result: JSON.stringify(answer)});
        else reject(Error("TIMEOUT"));
      }
      addEventListener("message", receive);
      parent.postMessage({type:"query", payload}, parentOrigin);
    });
  }
};
const reportSize = () => parent.postMessage({
  type: "height",
  height: document.body.scrollHeight,
  receipt: !!document.querySelector(".receipt-finance")
}, parentOrigin);
addEventListener("DOMContentLoaded", () => {
  new ResizeObserver(reportSize).observe(document.body);
  reportSize();
});
</script>`;
  const policy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src data:">`;
  frame.srcdoc = widget.html.replace(/<!doctype html>/i, doctype => doctype + policy + fonts)
    .replace(/<script>/, () => bridge + "<script>");
}

window.addEventListener("message", async (event) => {
  if (event.source !== frame.contentWindow || event.origin !== "null") return;
  const data = event.data;
  if (data?.type === "height") {
    frame.toggleAttribute("data-receipt", data.receipt === true);
    frame.style.height = Math.max(50, Number(data.height) || 0) + "px";
    return;
  }
  if (data?.type !== "query" || typeof data.payload !== "string") return;
  const bytes = new TextEncoder().encode(data.payload).length;
  $("payload").textContent = data.payload;
  $("payload-size").textContent = bytes + " / 64 bytes";
  $("payload-size").toggleAttribute("data-fail", bytes > 64);
  let answer;
  try {
    answer = await api("widget-query", {payload: data.payload, day: frameState.day, edit: frameState.edit});
  } catch {
    answer = {error: "Стенд недоступен. Проверьте, что сервер запущен."};
  }
  event.source.postMessage({type:"answer", answer}, "*");
  await refreshMessages();
});

function addMessage(message) {
  const title = /^(Правила бани|Последние заявки|Заявка №\d+)(?=\n)/.exec(message.text ?? "");
  if (title) {
    const bubble = node(messages, "p", "", "bubble");
    node(bubble, "span", title[0], "bubble-heading");
    bubble.append(message.text.slice(title[0].length));
  } else {
    node(messages, "p", message.text, "bubble");
  }
  const keys = (message.reply_markup?.inline_keyboard ?? []).flat()
    .filter(({callback_data}) => /^(my_requests$|mylnya:|new_calculation$)|:(confirm_contact|edit_contact)$/.test(callback_data ?? ""));
  if (!keys.length) return;
  const replies = node(messages, "div", "", "replies");
  for (const key of keys) {
    const button = node(replies, "button", key.text);
    button.addEventListener("click", async () => {
      const choices = [...replies.children];
      choices.forEach((choice) => choice.disabled = true);
      try {
        const isPrompt = /:(confirm_contact|edit_contact)$/.test(key.callback_data);
        await runAction(key.callback_data);
        if (isPrompt || /:cancel:|:ask:/.test(key.callback_data)) replies.remove();
        else choices.forEach((choice) => choice.disabled = false);
        if (rowsVisible) await showRows();
      } catch (error) {
        $("feedback").textContent = error.message;
        choices.forEach((choice) => choice.disabled = false);
      }
    });
  }
}

async function runAction(action) {
  $("feedback").textContent = "";
  const result = await api("callback", {action});
  if (result.error) throw Error(result.error);
  await refreshMessages();
  if (result.widget) {
    embed(result.widget);
    frame.scrollIntoView({block:"nearest"});
  }
}

async function refreshMessages() {
  if (polling) return;
  polling = true;
  try {
    const list = await api("messages?after=" + cursor);
    if (!Array.isArray(list)) return;
    for (const message of list) {
      cursor = message.id;
      addMessage(message);
    }
    if (list.length) endOfChat();
  } finally {
    polling = false;
  }
}

$("compose").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("text"), text = input.value.trim();
  if (!text) return;
  const send = event.submitter;
  send.disabled = true;
  $("feedback").textContent = "";
  try {
    const result = await api("message", {text});
    if (result.error) throw Error(result.error);
    node(messages, "p", text, "bubble mine");
    input.value = "";
    await refreshMessages();
    endOfChat();
  } catch (error) {
    $("feedback").textContent = error.message;
  } finally {
    send.disabled = false;
  }
});

function scenario(name) {
  const state = {...frameState, visit: frameState.visit.slice()};
  const base = Date.parse(state.day + "T00:00:00Z");
  const day = (new Date(base).getUTCDay() + 6) % 7;
  let offset = 1, hour = 14, duration = 3, birthday = 0;
  if (name === "day") while ((day + offset) % 7 > 3) offset++;
  if (name === "friday") while ((day + offset) % 7 !== 4) offset++;
  if (name === "promo") { hour = 17; duration = 5; birthday = 1; }
  if (name === "late") { hour = 24; duration = 2; }
  state.visit.splice(2, 5, offset, hour, duration, 5, birthday);
  embed(state);
  frame.scrollIntoView({block:"nearest"});
}

async function showRows() {
  const section = $("rows");
  rowsVisible = true;
  section.hidden = false;
  const rows = await api("inquiries");
  section.textContent = "";
  if (!Array.isArray(rows) || !rows.length) {
    node(section, "p", "Заявки появятся после подтверждения в чате.");
    return;
  }
  const table = node(section, "table", "");
  const header = node(node(table, "thead", ""), "tr", "");
  ["№", "Зал", "Визит (Омск)", "Итого", "Доставка"].forEach(name => node(header, "th", name));
  const body = node(table, "tbody", "");
  const delivery = {sent: widget.sheets ? "В таблице" : "Локально", ready: "В очереди", in_flight: "Отправка"};
  for (const row of rows) {
    const item = node(body, "tr", "");
    const visit = row.snapshot.start.slice(0, 16).replace("T", " ");
    [row.id, row.snapshot.hall, visit, row.snapshot.total + " ₽",
     row.status === "superseded" ? "Заменена" : delivery[row.delivery] || row.delivery]
      .forEach(value => node(item, "td", value));
  }
}

async function start() {
  widget = await api("widget");
  if (widget.error) throw Error(widget.error);
  const {raw, zlib} = widget.sizes;
  $("raw").textContent = raw + " / 32768";
  $("zlib").textContent = zlib + " / 4096 ";
  const verdict = node($("zlib"), "output", zlib <= 4096 ? "PASS" : "FAIL");
  verdict.toggleAttribute("data-fail", zlib > 4096);
  $("crm").textContent = widget.sheets ? "Google Sheets / Мыльня-Купальня" : "SQLite / локальная CRM";
  $("clock").textContent = new Intl.DateTimeFormat("ru", {
    hour:"2-digit", minute:"2-digit", timeZone:"Asia/Omsk"
  }).format(new Date());
  embed(widget.state);
  document.querySelectorAll("[data-case]").forEach(button =>
    button.addEventListener("click", () => scenario(button.dataset.case)));
  $("show-rows").addEventListener("click", () => showRows().catch(report));
  await refreshMessages();
  setInterval(() => refreshMessages().catch(report), 1200);
  setInterval(() => { if (rowsVisible) showRows().catch(report); }, 2500);
}

function report(error) {
  $("feedback").textContent = error.message;
}

start().catch(report);
