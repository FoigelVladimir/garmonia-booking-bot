const $ = (selector, root = document) => root.querySelector(selector);
const main = $("#main");
const side = $("#context");
const sheet = $("#booking-sheet");
const desktop = matchMedia("(min-width: 960px)");
const editor = $("#editor");
const confirmation = $("#confirmation");
const labels = {
  pending: "Ждёт ответа", confirmed: "Подтверждена", manual: "Ручная запись",
  rejected: "Отклонена", cancelled: "Отменена", expired: "Истекла", completed: "Завершена", held: "Временный холд",
};
const customerStatuses = { regular: "Обычный", vip: "Постоянник", blacklisted: "Чёрный список" };
const customerFilters = { all: "Все", vip: "Постоянники", blacklisted: "Чёрный список" };
const visitNames = { bathhouse: "Баня", cottage: "Коттедж", joint: "Совместно" };
const services = { bath: "Баня", cottage: "Коттедж", both: "Баня + Коттедж" };
const filters = { all: "Все статусы", active: "Активные", closed: "Отменённые и отклонённые", past: "Прошедшие" };
const money = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", maximumFractionDigits: 2, minimumFractionDigits: 0 });
let activeLoad;
let lastDay;
let lastCalendar;
let focusHeading = false;
let backgroundKey;
let panelKey;
let sheetScroll;
let clockOffset = 0;
let customerQuery = "";
let customerSearchTimer;
let lookupTimer;
let lookupRequest;
let autofilledName;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action, className) {
  const node = element("button", text, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function crmLink(text, path, className) {
  const node = element("a", text, className);
  node.href = path;
  node.dataset.crm = "";
  return node;
}

function pathState() {
  const query = new URLSearchParams(location.search);
  const tab = query.get("tab");
  const scope = query.get("scope");
  const page = Number(query.get("page"));
  return {
    tab: ["pending", "all", "customers"].includes(tab) ? tab : "schedule",
    customer: tab === "customers" && /^[a-f0-9-]{36}$/i.test(query.get("customer")) ? query.get("customer") : undefined,
    customerStatus: Object.hasOwn(customerFilters, query.get("customer_status")) ? query.get("customer_status") : "all",
    date: /^\d{4}-\d{2}-\d{2}$/.test(query.get("date")) ? query.get("date") : "",
    resource: query.get("resource") === "cottage" ? "cottage" : "bathhouse",
    month: /^\d{4}-(0[1-9]|1[0-2])$/.test(query.get("month")) ? query.get("month") : "",
    scope: Object.hasOwn(filters, scope) ? scope : "all",
    page: Number.isSafeInteger(page) && page >= 0 && page < 1000000 ? page : 0,
    card: /^\/admin\/bookings\/([a-f0-9-]{36})$/i.exec(location.pathname)?.[1],
  };
}

function url(state, patch = {}) {
  const next = { ...state, ...patch };
  const query = new URLSearchParams();
  if (next.tab !== "schedule") query.set("tab", next.tab);
  if (next.date) query.set("date", next.date);
  if (next.resource === "cottage") query.set("resource", next.resource);
  if (next.month) query.set("month", next.month);
  if (next.scope !== "all") query.set("scope", next.scope);
  if (next.page) query.set("page", next.page);
  if (next.tab === "customers" && next.customer) query.set("customer", next.customer);
  if (next.tab === "customers" && next.customerStatus !== "all") query.set("customer_status", next.customerStatus);
  const suffix = query.size ? "?" + query : "";
  return (next.card ? "/admin/bookings/" + next.card : "/admin") + suffix;
}

function navigate(path) {
  if (path !== location.pathname + location.search) {
    const previous = pathState();
    history.pushState({}, "", path);
    const next = pathState();
    focusHeading = previous.tab !== next.tab || previous.date !== next.date ||
      previous.resource !== next.resource || previous.month !== next.month ||
      previous.scope !== next.scope || previous.page !== next.page;
    if (focusHeading) window.scrollTo(0, 0);
  }
  load();
}

async function api(path, options) {
  const response = await fetch(path, { ...options, headers: { Accept: "application/json", ...options?.headers }, cache: "no-store" });
  const json = response.headers.get("content-type")?.includes("application/json") ? await response.json() : {};
  if (!response.ok) {
    const error = new Error(json.message || "Запрос не выполнен.");
    error.status = response.status;
    error.field = json.field;
    throw error;
  }
  return json;
}

function showError(target, error, retry) {
  const disconnected = !error.status || error.status >= 500;
  const message = disconnected ? "Нет связи с сервером." :
    error.status === 401 ? "Требуется вход администратора." :
    error.status === 403 ? "Доступ истёк. Повторите запрос или войдите снова." :
    error.status === 422 && !error.field ? "Проверьте введённые данные." : error.message;
  target.hidden = false;
  target.replaceChildren(element("p", message));
  if (disconnected || error.status === 403) target.append(button("Повторить", retry));
  if (error.status === 401 || error.status === 403) {
    const reload = element("a", "Войти снова", "button");
    reload.href = location.href;
    target.append(reload);
  }
}

function dateText(value) {
  return value?.slice(0, 10).split("-").reverse().join(".") || "Дата уточняется";
}

function clock(value) { return value?.slice(11, 16) || ""; }
function dateTime(value) { return value ? dateText(value) + " " + clock(value) : ""; }
function interval(row) {
  if (!row.start_at) return dateText(row.visit_day);
  if (!row.end_at) return dateTime(row.start_at);
  const end = row.start_at.slice(0, 10) === row.end_at.slice(0, 10) ? clock(row.end_at) : dateTime(row.end_at);
  return dateTime(row.start_at) + " – " + end;
}

function addDay(day, amount) {
  const date = new Date(day + "T12:00:00Z");
  date.setUTCDate(date.getUTCDate() + amount);
  return date.toISOString().slice(0, 10);
}

function heading(title, subtitle) {
  const group = element("div", null, "stack");
  const h1 = element("h1", title);
  h1.tabIndex = -1;
  group.append(h1);
  if (subtitle) group.append(element("p", subtitle, "muted"));
  return group;
}

function badge(text, style) { return element("span", text, "badge " + style); }

function count(value) {
  const target = $("#pending-count");
  target.textContent = value;
  target.hidden = value == null;
}

const dayName = new Intl.DateTimeFormat("ru-RU", { weekday: "short", timeZone: "UTC" });
const dayHeading = new Intl.DateTimeFormat("ru-RU", { weekday: "short", day: "numeric", month: "long", timeZone: "UTC" });
const monthHeading = new Intl.DateTimeFormat("ru-RU", { month: "long", year: "numeric", timeZone: "UTC" });
const halfHour = 30 * 60 * 1000;

function civilDate(day) {
  return new Date(day + "T12:00:00Z");
}

function weekStart(day) {
  return addDay(day, -((civilDate(day).getUTCDay() + 6) % 7));
}

function capital(text) {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

function resourceTabs(state) {
  const tabs = element("div", null, "segments resource-tabs");
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Ресурс расписания");
  for (const [resource, label] of [["bathhouse", "Баня"], ["cottage", "Коттедж"]]) {
    const link = crmLink(label, url(state, { resource, card: undefined }), "button");
    if (resource === state.resource) link.setAttribute("aria-current", "true");
    tabs.append(link);
  }
  return tabs;
}

function renderCottage(data, state) {
  lastCalendar = data;
  const section = element("section", null, "surface stack cottage-calendar");
  const title = element("div", null, "section-heading");
  title.append(element("h2", "Коттедж"), resourceTabs(state));
  const toolbar = element("div", null, "section-heading month-heading");
  const tools = element("div", null, "controls");
  const selectMonth = month => navigate(url(state, { month, card: undefined }));
  for (const [text, label, target] of [
    ["←", "Предыдущий месяц", addDay(data.first, -1)], ["→", "Следующий месяц", data.end],
  ]) {
    const arrow = button(text, () => selectMonth(target.slice(0, 7)));
    arrow.setAttribute("aria-label", label);
    tools.append(arrow);
  }
  tools.append(button("Текущий месяц", () => selectMonth(data.today.slice(0, 7))));
  toolbar.append(heading(capital(monthHeading.format(civilDate(data.first)))), tools);

  const occupied = new Map();
  for (const row of data.items) {
    for (let day = row.check_in_date < data.first ? data.first : row.check_in_date;
         day < data.end && day < row.check_out_date; day = addDay(day, 1)) {
      if (!occupied.has(day)) occupied.set(day, row);
    }
  }
  const arrivals = data.items.filter(row => row.check_in_date >= data.first && row.check_in_date < data.end).length;
  const plural = new Intl.PluralRules("ru-RU");
  const summary = arrivals + " " + ({ one: "заезд", few: "заезда" }[plural.select(arrivals)] || "заездов") +
    " · " + occupied.size + " " + ({ one: "ночь", few: "ночи" }[plural.select(occupied.size)] || "ночей");
  const grid = element("div", null, "month-grid");
  grid.setAttribute("aria-label", "Ночи проживания");
  for (const day of ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]) grid.append(element("span", day, "month-weekday"));
  for (let day = weekStart(data.first); day < data.first; day = addDay(day, 1)) {
    const blank = element("span", null, "month-blank");
    blank.setAttribute("aria-hidden", "true");
    grid.append(blank);
  }
  for (let day = data.first; day < data.end; day = addDay(day, 1)) {
    const row = occupied.get(day);
    const name = row?.guest_name?.trim().split(/\s+/)[0];
    const caption = capital(dayHeading.format(civilDate(day)));
    const cell = row
      ? crmLink(null, url(state, { card: row.booking_id }), "month-night " + row.status)
      : button(null, () => openEditor({ visit_type: "cottage", check_in_date: day }), "month-night free");
    cell.append(element("span", Number(day.slice(8)), "month-number"));
    if (day === data.today) cell.classList.add("today");
    if (row) {
      cell.dataset.booking = row.booking_id;
      const joint = row.visit_type === "joint";
      cell.setAttribute("aria-label", [caption, labels[row.status], name, joint ? "Баня + Коттедж" : ""].filter(Boolean).join(", "));
      cell.append(element("span", name || (row.status === "held" ? "Холд" : "#" + row.public_number), "month-guest"));
      if (joint) cell.append(element("span", "+ Баня", "month-joint"));
      const weekday = civilDate(day).getUTCDay();
      if (weekday !== 1 && occupied.get(addDay(day, -1)) === row) cell.classList.add("continues");
      if (weekday !== 0 && occupied.get(addDay(day, 1)) === row) cell.classList.add("continues-next");
    } else {
      cell.disabled = day < data.today;
      cell.setAttribute("aria-label", caption + (cell.disabled ? ", прошедшая дата" : ", свободно, создать запись"));
    }
    grid.append(cell);
  }
  const legend = element("div", null, "controls month-legend");
  legend.append(badge("Подтверждена / вручную", "confirmed"), badge("Ждёт ответа", "pending"), badge("Холд", "held"));
  section.append(title, toolbar, element("p", summary, "muted"), grid, legend);
  main.append(section);
}

function renderWeek(data, week) {
  const section = element("section", null, "surface calendar");
  const header = element("div", null, "section-heading");
  const title = element("h1", capital(dayHeading.format(civilDate(data.day))));
  title.tabIndex = -1;
  const tools = element("div", null, "controls");
  const selectDay = date => navigate(url(pathState(), { date, card: undefined }));
  if (data.day !== data.today) tools.append(button("Сегодня", () => selectDay(data.today)));
  const picker = element("label", null, "calendar-picker");
  const icon = element("span", "▦");
  icon.setAttribute("aria-hidden", "true");
  const input = element("input");
  input.type = "date";
  input.value = data.day;
  input.setAttribute("aria-label", "Выбрать дату");
  input.addEventListener("change", () => { if (input.value) selectDay(input.value); });
  picker.append(icon, input);
  const refresh = button("↻", async () => {
    refresh.disabled = true;
    refresh.classList.add("spinning");
    try { await load({ refresh: true }); }
    finally {
      refresh.disabled = false;
      refresh.classList.remove("spinning");
    }
  }, "refresh");
  refresh.setAttribute("aria-label", "Обновить");
  tools.append(picker, refresh);
  header.append(title, tools);

  const rail = element("div", null, "week");
  const weekArrow = (direction, label) => {
    const shift = button(direction < 0 ? "‹" : "›", () => selectDay(addDay(data.day, direction * 7)), "week-arrow");
    shift.setAttribute("aria-label", label);
    return shift;
  };
  rail.append(weekArrow(-1, "Предыдущая неделя"));
  for (const item of week.days) {
    const day = civilDate(item.day);
    const cell = button(null, () => selectDay(item.day), "week-day");
    if ([0, 6].includes(day.getUTCDay())) cell.classList.add("weekend");
    if (item.day === data.day) cell.setAttribute("aria-current", "date");
    const dots = element("span", null, "week-dots");
    dots.setAttribute("aria-hidden", "true");
    const description = [capital(dayHeading.format(day))];
    for (const [status, name] of [["pending", "Ждут ответа"], ["confirmed", "Подтверждённые и ручные"]]) {
      if (item[status]) {
        dots.append(element("i", null, status));
        description.push(name + " " + item[status]);
      }
    }
    cell.setAttribute("aria-label", description.join(", "));
    cell.append(element("span", capital(dayName.format(day))), element("strong", day.getUTCDate()), dots);
    rail.append(cell);
  }
  rail.append(weekArrow(1, "Следующая неделя"));
  section.append(header, rail);
  return section;
}

function place(node, start, end, gridStart, gridEnd) {
  const top = Math.max(start, gridStart);
  const bottom = Math.min(end, gridEnd);
  if (bottom <= top) return false;
  node.style.setProperty("--offset", (top - gridStart) / halfHour);
  node.style.setProperty("--length", (bottom - top) / halfHour);
  return true;
}

function renderDay(data, week, state) {
  lastDay = data;
  clockOffset = Date.parse(data.now) - Date.now();
  main.append(renderWeek(data, week));
  const content = element("section", null, "surface stack");
  const title = element("div", null, "section-heading");
  const slots = data.slots;
  const gridStart = Date.parse(slots[0]?.start);
  const gridEnd = Date.parse(slots.at(-1)?.end);
  const closing = Date.parse(data.closing_at);
  const occupied = data.intervals.map(item => ({
    ...item, start: Date.parse(item.start_at), end: Date.parse(item.end_at), buffer: Date.parse(item.buffer_end_at),
  }));
  const visits = occupied.filter(entry => entry.id && entry.start < gridEnd && entry.end > gridStart && entry.end > entry.start);
  const visitsCount = new Set(visits.map(entry => entry.id)).size;
  const hours = visits.reduce((sum, entry) =>
    sum + (Math.min(gridEnd, entry.end) - Math.max(gridStart, entry.start)) / 3600000, 0);
  const plural = new Intl.PluralRules("ru-RU").select(visitsCount);
  const summary = visitsCount
    ? visitsCount + " " + ({ one: "визит", few: "визита" }[plural] || "визитов") + " · " +
      hours.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " ч"
    : occupied.length ? "Есть временный резерв или уборка" : "Свободный день";
  title.append(element("h2", "Баня"), resourceTabs(state));
  const timeline = element("div", null, "timeline");
  timeline.setAttribute("aria-label", "Время и занятость бани");
  timeline.dataset.start = gridStart;
  timeline.dataset.closing = closing;
  timeline.dataset.today = data.day === data.today ? "true" : "false";
  for (const slot of slots) {
    const start = Date.parse(slot.start);
    const end = Date.parse(slot.end);
    const time = clock(slot.start);
    const line = element("div", null, "time-row" + (time.endsWith(":00") ? " exact-hour" : ""));
    const tick = element("time", time, "tick");
    tick.dateTime = slot.start;
    const isFree = slot.available && !occupied.some(entry => start < entry.buffer && end > entry.start);
    const space = isFree
      ? button("+ Записать на " + time, () => openEditor({
        start_at: slot.start, hours: Math.min(6, Math.floor((closing - start) / halfHour)) / 2,
      }), "open-slot")
      : element("span", null, "grid-space");
    line.append(tick, space);
    timeline.append(line);
  }
  const overlay = element("div", null, "timeline-overlay");
  for (const entry of occupied) {
    const held = entry.status === "held";
    const card = held ? element("div") :
      crmLink(null, url(state, { card: entry.id }));
    card.className = "visit-block " + entry.status;
    if (place(card, entry.start, entry.end, gridStart, gridEnd)) {
      const visibleDuration = Math.min(entry.end, gridEnd) - Math.max(entry.start, gridStart);
      if (visibleDuration < 2 * halfHour) card.classList.add("short");
      const time = clock(entry.start_at) + "–" + clock(entry.end_at);
      const status = held
        ? (visibleDuration < 2 * halfHour ? "Холд до " + clock(entry.hold_expires_at) : "Холд")
        : labels[entry.status];
      const top = element("span", null, "visit-line");
      top.append(element("strong", time), element("span", status, "visit-status"));
      if (entry.total_amount != null) top.append(element("span", money.format(entry.total_amount / 100), "visit-amount"));
      const description = held ? "Гость заполняет форму до " + clock(entry.hold_expires_at) :
        [entry.name, entry.guest_count ? "Гостей: " + entry.guest_count : ""].filter(Boolean).join(" · ");
      if (entry.id) {
        card.dataset.booking = entry.id;
        card.setAttribute("aria-label", ["Заявка #" + entry.public_number, time, status, description].filter(Boolean).join(", "));
      }
      card.append(top);
      if (description && visibleDuration >= halfHour * 2) {
        card.append(element("small", description, "visit-description"));
      }
      if (held) card.setAttribute("aria-label", time + ", " + description);
      overlay.append(card);
    }
    const buffer = element("div", "Уборка", "visit-buffer");
    if (place(buffer, entry.end, entry.buffer, gridStart, gridEnd)) overlay.append(buffer);
  }
  const nowLine = element("div", null, "now-line");
  nowLine.hidden = true;
  nowLine.setAttribute("aria-hidden", "true");
  overlay.append(nowLine);
  timeline.append(overlay);
  content.append(title, element("p", summary, "muted"), timeline);
  main.append(content);
  placeClock();
}

function placeClock() {
  const timeline = $(".timeline", main);
  if (!timeline) return;
  const line = $(".now-line", timeline);
  const now = Date.now() + clockOffset;
  const start = Number(timeline.dataset.start);
  line.hidden = timeline.dataset.today !== "true" || now < start || now >= Number(timeline.dataset.closing);
  if (!line.hidden) line.style.setProperty("--offset", (now - start) / halfHour);
}

function customerBadge(meta, showCount = false) {
  if (meta?.status === "blacklisted") return badge("ЧС", "blacklisted");
  if (meta?.status === "vip") return badge("Постоянник" + (showCount ? " · " + meta.visits_count : ""), "vip");
  return null;
}

function appendCustomerMeta(container, meta) {
  const marker = customerBadge(meta, true);
  if (marker) container.append(marker);
  if (meta?.admin_note_preview) container.append(element("span", meta.admin_note_preview, "customer-preview muted"));
}

function customerAmount(value) {
  return value == null ? "—" : money.format(value / 100);
}

function renderCustomers(data, state) {
  let search = $("#customer-search", main);
  if (!search) {
    main.replaceChildren(heading("Клиенты"));
    const controls = element("section", null, "surface stack");
    search = element("input");
    search.type = "search";
    search.id = "customer-search";
    search.placeholder = "Телефон (можно последние 4 цифры) или имя";
    search.setAttribute("aria-label", search.placeholder);
    search.autocomplete = "off";
    search.maxLength = 160;
    search.value = customerQuery;
    search.addEventListener("input", () => {
      clearTimeout(customerSearchTimer);
      customerSearchTimer = setTimeout(() => {
        if (!search.isConnected || pathState().tab !== "customers") return;
        customerQuery = search.value.trim();
        history.replaceState({}, "", url(pathState(), { page: 0 }));
        load();
      }, 250);
    });
    const chips = element("div", null, "controls");
    chips.id = "customer-filters";
    const results = element("section", null, "surface stack");
    results.id = "customer-results";
    results.setAttribute("aria-live", "polite");
    controls.append(search, chips);
    main.append(controls, results);
  }

  const chips = $("#customer-filters", main);
  chips.replaceChildren();
  for (const [status, text] of Object.entries(customerFilters)) {
    const link = crmLink(text, url(state, { customerStatus: status, page: 0 }), "button");
    if (state.customerStatus === status) link.setAttribute("aria-current", "true");
    chips.append(link);
  }
  const results = $("#customer-results", main);
  const list = element("ul", null, "results customer-list");
  for (const row of data.items) {
    const item = element("li");
    const link = crmLink(null, url(state, { customer: row.id, card: undefined }), "result");
    link.dataset.customer = row.id;
    const person = element("div");
    person.append(element("strong", row.name || "Без имени"), element("span", row.phone, "muted"));
    if (row.admin_note) person.append(element("span", row.admin_note, "customer-preview muted"));
    const statistics = element("div", null, "customer-row-stats");
    statistics.append(customerBadge(row) || badge("Обычный", "regular"),
      element("span", "Визитов: " + row.visits_count),
      element("span", "Ср. чек: " + customerAmount(row.avg_check)));
    link.append(person, statistics);
    item.append(link);
    list.append(item);
  }
  results.replaceChildren(data.items.length ? list : element("p", "Клиенты не найдены.", "muted"));
  if (state.page || data.has_more) {
    const pagination = element("div", null, "pagination");
    if (state.page) pagination.append(crmLink("Назад", url(state, { page: state.page - 1 }), "button"));
    if (data.has_more) pagination.append(crmLink("Далее", url(state, { page: state.page + 1 }), "button"));
    results.append(pagination);
  }
}

function renderCustomerCard(row, state, target) {
  target.append(crmLink("← К клиентам", url(state, { customer: undefined }), "button"));
  const title = heading(row.name || "Без имени");
  const titleLine = element("div", null, "customer-profile-title");
  const marker = customerBadge(row) || badge("Обычный", "regular");
  titleLine.append(title, marker);
  target.append(titleLine);
  const contacts = element("div", null, "contact-tools");
  if (validPhone(row.phone)) {
    const phone = element("a", row.phone, "phone");
    phone.href = "tel:" + row.phone;
    const copied = element("span", null, "muted");
    copied.setAttribute("role", "status");
    contacts.append(phone, copyPhone(row.phone, copied), copied);
  } else {
    contacts.append(element("strong", row.phone, "phone"));
  }
  target.append(contacts);

  const stats = element("dl", null, "customer-stats surface");
  for (const [label, value] of [["Визитов", row.visits_count],
    ["Средний чек", customerAmount(row.avg_check)],
    ["Последний визит", row.last_visit_at ? dateText(row.last_visit_at) : "—"]]) {
    const item = element("div");
    item.append(element("dt", label, "muted"), element("dd", value));
    stats.append(item);
  }
  target.append(stats);

  const form = element("form", null, "surface stack customer-form");
  const name = element("input");
  name.name = "name";
  name.autocomplete = "off";
  name.required = true;
  name.minLength = 2;
  name.maxLength = 60;
  name.value = row.name;
  const nameLabel = element("label", "Имя");
  nameLabel.append(name);
  const status = element("fieldset");
  const controls = element("div", null, "segments");
  status.append(element("legend", "Статус"), controls);
  for (const [key, label] of Object.entries(customerStatuses)) {
    const option = element("label");
    const radio = element("input");
    radio.type = "radio";
    radio.name = "status";
    radio.value = key;
    radio.checked = row.status === key;
    option.append(radio, element("span", label));
    controls.append(option);
  }
  const note = element("textarea");
  note.name = "admin_note";
  note.rows = 3;
  note.maxLength = 500;
  note.value = row.admin_note || "";
  const noteLabel = element("label", "Пометка для администратора");
  noteLabel.append(note);
  const feedback = element("span", null, "muted");
  feedback.setAttribute("role", "status");
  const error = element("div", null, "error");
  error.setAttribute("role", "alert");
  error.hidden = true;
  const save = element("button", "Сохранить", "primary");
  save.type = "submit";
  save.disabled = true;
  const footer = element("footer");
  footer.append(save, feedback);
  form.append(nameLabel, status, noteLabel, error, footer);

  const changes = () => Object.fromEntries(Object.entries(Object.fromEntries(new FormData(form)))
    .filter(([key, value]) => value !== (row[key] || "")));
  form.addEventListener("input", () => {
    feedback.textContent = "";
    save.disabled = !Object.keys(changes()).length;
    form.dataset.dirty = String(!save.disabled);
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (save.disabled || document.body.dataset.writing) return;
    const fields = changes();
    save.disabled = true;
    error.hidden = true;
    const inputs = [...form.querySelectorAll("input, textarea")];
    inputs.forEach(input => { input.disabled = true; });
    document.body.dataset.writing = "true";
    save.textContent = "Сохраняем…";
    try {
      const session = await api("/admin/api/session");
      const result = await api("/admin/api/customers/" + row.id, {
        method: "PATCH",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf },
        body: JSON.stringify(fields),
      });
      Object.assign(row, result);
      name.value = row.name;
      form.elements.status.value = row.status;
      note.value = row.admin_note || "";
      $("h1", title).textContent = row.name;
      titleLine.lastChild.replaceWith(customerBadge(row) || badge("Обычный", "regular"));
      document.title = row.name + " — Гармония";
      form.dataset.dirty = "false";
      feedback.textContent = "Сохранено";
      backgroundKey = null;
      load();
    } catch (err) {
      showError(error, err, () => form.requestSubmit());
    } finally {
      inputs.forEach(input => { input.disabled = false; });
      delete document.body.dataset.writing;
      save.textContent = "Сохранить";
      save.disabled = !Object.keys(changes()).length;
    }
  });
  target.append(form);

  const history = detailSection("История визитов");
  const list = element("ul", null, "results");
  for (const visit of row.history) {
    const item = element("li");
    const link = crmLink(null, url(state, { card: visit.id }), "result");
    const info = element("div");
    info.append(element("strong", "#" + visit.public_number + " · " + (visitNames[visit.visit_type] || "Визит")),
      element("span", interval(visit), "muted"));
    const values = element("div");
    values.append(element("span", customerAmount(visit.total_price), "money"), badge(labels[visit.status], visit.status));
    link.append(info, values);
    item.append(link);
    list.append(item);
  }
  history.append(row.history.length ? list : element("p", "Заявок пока нет.", "muted"));
  target.append(history);
}

function renderList(data, state) {
  count(data.pending_count);
  const pending = state.tab === "pending";
  main.append(heading(pending ? "Ждут ответа" : "Все заявки"));
  if (!pending) {
    const select = element("select");
    select.setAttribute("aria-label", "Статус заявки");
    for (const [key, name] of Object.entries(filters)) {
      const option = element("option", name);
      option.value = key;
      select.append(option);
    }
    select.value = state.scope;
    select.addEventListener("change", () => navigate(url(state, { scope: select.value, page: 0 })));
    main.append(select);
  }
  const content = element("section", null, "surface stack");
  const results = element("ul", null, "results");
  for (const row of data.items) {
    const li = element("li");
    const link = crmLink(null, url(state, { card: row.id }), "result");
    const text = element("div");
    text.append(element("strong", "#" + row.public_number + " · " + (row.name || services[row.service] || "Запись")),
      element("span", interval(row), "muted"), badge(services[row.service] || "Визит", "resource-badge"));
    appendCustomerMeta(text, row.customer_meta);
    const values = element("div");
    values.append(element("strong", row.total_amount == null ? "Уточняется" : money.format(row.total_amount / 100), "money"),
      badge(labels[row.status], row.status));
    link.append(text, values);
    li.append(link);
    results.append(li);
  }
  content.append(data.items.length ? results : element("p", "Заявок нет.", "muted"));
  if (state.page || data.has_more) {
    const pagination = element("div", null, "pagination");
    if (state.page) pagination.append(crmLink("Назад", url(state, { page: state.page - 1 }), "button"));
    if (data.has_more) pagination.append(crmLink("Далее", url(state, { page: state.page + 1 }), "button"));
    content.append(pagination);
  }
  main.append(content);
}

function detailSection(title) {
  const section = element("section", null, "surface detail");
  section.append(element("h2", title));
  return section;
}

function renderCard(row, state, target) {
  const back = crmLink(state.tab === "customers" ? "← К клиенту" : desktop.matches && state.tab === "schedule" ? "← К очереди" :
    "← " + ({ schedule: "Назад к расписанию", pending: "Назад к очереди", all: "Все заявки" })[state.tab],
    url(state, { card: undefined }), "button");
  const header = element("div", null, "section-heading");
  header.append(back, badge(labels[row.status], row.status));
  const label = row.public_number == null ? "Временный холд" : "Заявка #" + row.public_number;
  target.append(header, heading(label, interval(row)));
  if (row.hold_expires_at) target.append(element("p", "Действует до " + dateTime(row.hold_expires_at), "muted"));

  const contact = detailSection("Контакты гостя");
  const identity = element("div", null, "contact-tools");
  const meta = row.customer_meta;
  if (meta) {
    const profile = crmLink(row.name || "Карточка клиента", url(state, {
      tab: "customers", customer: meta.id, card: undefined, page: 0,
    }));
    profile.setAttribute("aria-label", "Карточка клиента: " + (row.name || "Без имени"));
    identity.append(profile);
  } else {
    identity.append(element("p", row.name || "Имя не указано"));
  }
  const marker = customerBadge(meta, true);
  if (marker) identity.append(marker);
  contact.append(identity);
  if (meta?.admin_note_preview) contact.append(element("p", meta.admin_note_preview, "customer-alert " + meta.status));
  if (validPhone(row.phone)) {
    const tools = element("div", null, "contact-tools");
    const phone = element("a", row.phone, "phone");
    phone.href = "tel:" + row.phone;
    const copied = element("p", null, "muted notice");
    copied.setAttribute("role", "status");
    tools.append(phone, copyPhone(row.phone, copied));
    contact.append(tools, copied);
  } else {
    contact.append(element("p", row.phone || "Телефон не указан", "muted"));
  }
  contact.append(element("p", row.consent_accepted_at
    ? "Согласия приняты " + dateTime(row.consent_accepted_at) + " · версия " + (row.policy_version || "—")
    : "Согласие через веб-форму отсутствует.", "muted"));
  if (row.rules_accepted_at) {
    contact.append(element("p", "Ознакомление с правилами " + dateTime(row.rules_accepted_at), "muted"));
  }
  if (row.status !== "held") target.append(contact);

  const visit = detailSection("Визит");
  visit.append(element("strong", services[row.service] || "Визит"));
  const bath = row.intervals.bathhouse;
  const cottage = row.intervals.cottage;
  if (bath) {
    const section = element("section", null, "visit-details");
    section.append(element("h3", "Баня"));
    section.append(element("p", interval({ start_at: bath.start, end_at: bath.end })),
      element("p", "Санитарный буфер: " + row.buffer_minutes + " мин, до " + clock(bath.buffer_end), "muted"));
    if (row.guest_count) section.append(element("p", "Гостей: " + row.guest_count));
    visit.append(section);
  }
  if (cottage) {
    const section = element("section", null, "visit-details");
    section.append(element("h3", "Коттедж"));
    section.append(element("p", "Заезд " + dateTime(cottage.start)),
      element("p", "Выезд " + dateTime(cottage.end)));
    if (row.cottage_guests) section.append(element("p", "Гостей: " + row.cottage_guests));
    visit.append(section);
  } else if (row.service !== "bath") {
    visit.append(element("p", "Коттедж: интервал не зарезервирован", "muted"));
  }
  if (row.options.length) {
    const list = element("ul", null, "options");
    for (const option of row.options) list.append(element("li", option));
    visit.append(list);
  }
  visit.append(element("p", row.total_amount == null ? "Стоимость уточняется" : "Предварительная сумма " + money.format(row.total_amount / 100)));
  if (row.prepay_amount != null) {
    visit.append(element("p", "Предоплата " + money.format(row.prepay_amount / 100), "muted"));
  } else if (row.status !== "manual") {
    visit.append(element("p", "Предоплата согласуется с администратором.", "muted"));
  }
  target.append(visit);
  if (row.admin_note) {
    const note = detailSection("Заметка администратора");
    note.append(element("p", row.admin_note, "note"));
    target.append(note);
  }

  const actions = element("section", null, "surface actions");
  const error = element("div", null, "error");
  error.hidden = true;
  error.setAttribute("role", "alert");
  if (row.status === "pending") {
    if (bath || cottage) {
      actions.append(button("Подтвердить", event => submit(event.currentTarget,
        "/admin/bookings/" + row.id + "/status", { status: "confirmed" }, error, null), "primary"));
    }
    actions.append(button("Отклонить", () => confirmAction(row, "rejected")));
  }
  if ((bath || cottage) && ["pending", "confirmed", "manual"].includes(row.status)) {
    actions.append(button("Перенести", () => openEditor(row, true)));
  }
  if (["confirmed", "manual"].includes(row.status)) {
    actions.append(button("Отменить", () => confirmAction(row, "cancelled")));
  }
  if (actions.children.length) target.append(error, actions);
}

function renderQueue(data, state) {
  const title = element("div", null, "section-heading");
  title.append(element("h2", "Ждут ответа"), badge(data.pending_count, "pending"));
  side.append(title);
  if (!data.items.length) {
    side.append(element("p", "Новых заявок нет", "muted"));
    return;
  }
  const list = element("ul", null, "results queue");
  for (const row of data.items.slice(0, 6)) {
    const item = element("li");
    const link = crmLink(null, url(state, { card: row.id }), "result");
    const info = element("div");
    info.append(element("strong", row.name || "Заявка #" + row.public_number),
      element("span", "#" + row.public_number + " · " + interval(row), "muted"),
      badge(services[row.service] || "Визит", "resource-badge"));
    const values = element("div");
    appendCustomerMeta(info, row.customer_meta);
    values.append(element("span", row.total_amount == null ? "Уточняется" : money.format(row.total_amount / 100), "money"),
      element("span", "Открыть →", "queue-open"));
    link.append(info, values);
    item.append(link);
    if (validPhone(row.phone)) {
      const phone = element("a", "Позвонить", "button");
      phone.href = "tel:" + row.phone;
      const tools = element("div", null, "queue-tools");
      const copied = element("span", null, "muted");
      copied.setAttribute("role", "status");
      tools.append(phone, copyPhone(row.phone, copied), copied);
      item.append(tools);
    }
    list.append(item);
  }
  side.append(list);
  if (data.pending_count > 6) side.append(crmLink("Вся очередь", url(state, { tab: "pending", page: 0 }), "button"));
}

function validPhone(phone) {
  return /^\+[1-9][0-9]{7,14}$/.test(phone || "");
}

function copyPhone(phone, feedback) {
  return button("Скопировать номер", async () => {
    try {
      await navigator.clipboard.writeText(phone);
      feedback.textContent = "Скопировано";
    } catch {
      feedback.textContent = "Копирование недоступно.";
    }
  });
}

function routeLinks(state) {
  for (const tab of document.querySelectorAll("[data-tab]")) {
    tab.href = url(state, { tab: tab.dataset.tab, card: undefined, customer: undefined, page: 0 });
    if (tab.dataset.tab === state.tab) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
}

function closeSheet() {
  if (!sheet.open) return;
  sheet.close();
  document.body.classList.remove("sheet-open");
  if (sheetScroll != null) window.scrollTo(0, sheetScroll);
  sheetScroll = undefined;
}

function highlight(state) {
  for (const block of main.querySelectorAll("[data-booking], [data-customer]")) {
    if (block.dataset.booking ? block.dataset.booking === state.card : block.dataset.customer === state.customer) block.setAttribute("aria-current", "true");
    else block.removeAttribute("aria-current");
  }
}

function errorPanel(target, error, retry) {
  const banner = element("div", null, "error");
  banner.setAttribute("role", "alert");
  target.replaceChildren(banner);
  showError(banner, error, retry);
}

async function load({ refresh = false, quiet = false } = {}) {
  activeLoad?.abort();
  const controller = new AbortController();
  activeLoad = controller;
  const state = pathState();
  const options = { signal: controller.signal };
  const customerTab = state.tab === "customers";
  const selected = state.card || state.customer;
  const showSide = desktop.matches && (state.tab === "schedule" || customerTab);
  const showSheet = selected && !showSide;
  if (!showSheet) closeSheet();
  side.hidden = !showSide;
  const panel = showSide ? side : sheet;
  routeLinks(state);

  try {
    let record;
    if (state.card && state.tab === "schedule" && (state.resource === "cottage" ? !state.month : !state.date)) {
      record = await api("/admin/api/bookings/" + state.card, options).catch(error => ({ error }));
      if (controller.signal.aborted) return;
      if (state.resource === "cottage") state.month = record.intervals?.cottage?.start.slice(0, 7) || "";
      else state.date = record.intervals?.bathhouse?.start.slice(0, 10) || record.visit_day || "";
    }
    const key = customerTab ? JSON.stringify([state.tab, state.customerStatus, customerQuery, state.page])
      : [state.tab, state.resource, state.date, state.month, state.scope, state.page].join("|");
    const needsBackground = refresh || backgroundKey !== key;
    const detailKey = selected ? (state.card ? "booking|" : "customer|") + selected + (showSide ? "|side" : "|sheet") : null;
    const hasEdits = quiet && $(".customer-form[data-dirty='true']", panel);
    const needsDetail = detailKey && (panelKey !== detailKey || refresh && !hasEdits);
    const detailRoute = "/admin/api/" + (state.card ? "bookings/" : "customers/") + selected;
    const detail = needsDetail ? record || api(detailRoute, options).catch(error => ({ error })) : null;
    const pending = state.tab === "schedule" && (needsBackground || !state.card || refresh)
      ? api("/admin/api/bookings?scope=pending", options).catch(error => ({ error })) : null;

    if (needsBackground) {
      if (customerTab) {
        const params = new URLSearchParams({ q: customerQuery, status: state.customerStatus, offset: state.page * 50 });
        const data = await api("/admin/api/customers?" + params, options);
        if (controller.signal.aborted) return;
        renderCustomers(data, state);
      } else if (state.tab === "schedule" && state.resource === "cottage") {
        const month = state.month || state.date.slice(0, 7);
        const data = await api("/admin/api/cottage/calendar" + (month ? "?month=" + month : ""), options);
        if (controller.signal.aborted) return;
        state.month = data.month;
        history.replaceState({}, "", url(state));
        routeLinks(state);
        main.replaceChildren();
        renderCottage(data, state);
      } else if (state.tab === "schedule") {
        const day = await api("/admin/api/day" + (state.date ? "?date=" + state.date : ""), options);
        if (controller.signal.aborted) return;
        state.date = day.day;
        history.replaceState({}, "", url(state));
        routeLinks(state);
        const week = await api("/admin/api/schedule/summary?from=" + weekStart(day.day) + "&days=7", options);
        if (controller.signal.aborted) return;
        main.replaceChildren();
        renderDay(day, week, state);
      } else {
        const scope = state.tab === "pending" ? "pending" : state.scope;
        const data = await api("/admin/api/bookings?scope=" + scope + "&offset=" + state.page * 50, options);
        if (controller.signal.aborted) return;
        main.replaceChildren();
        renderList(data, state);
      }
      backgroundKey = customerTab ? key : [state.tab, state.resource, state.date, state.month, state.scope, state.page].join("|");
    }
    highlight(state);
    if (needsDetail) {
      const row = await detail;
      if (controller.signal.aborted) return;
      if (row.error) {
        // Clear a previous card before displaying an access or read error.
        errorPanel(panel, row.error, () => load({ refresh: true }));
        const back = crmLink("← Назад", url(state, state.card ? { card: undefined } : { customer: undefined }), "button");
        panel.prepend(back);
        panelKey = null;
      } else {
        panel.replaceChildren();
        if (state.card) renderCard(row, state, panel);
        else renderCustomerCard(row, state, panel);
        panelKey = detailKey;
      }
      if (showSheet) sheet.setAttribute("aria-label", state.card ? "Карточка заявки" : "Карточка клиента");
      if (showSheet && !sheet.open) {
        sheetScroll = window.scrollY;
        sheet.scrollTop = 0;
        sheet.showModal();
        document.body.classList.add("sheet-open");
      }
    }
    if (!selected) {
      panelKey = null;
      if (customerTab && showSide) side.replaceChildren(element("p", "Выберите клиента из списка.", "muted"));
    }
    if (pending) {
      const data = await pending;
      if (controller.signal.aborted) return;
      if (data.error) {
        if ([401, 403].includes(data.error.status)) count(null);
        if (showSide && !state.card && !quiet) errorPanel(side, data.error, () => load({ refresh: true }));
      } else {
        count(data.pending_count);
        if (showSide && !state.card) {
          side.replaceChildren();
          renderQueue(data, state);
        }
      }
    }
    const h1 = selected ? $("h1", panel) : $("h1", main);
    document.title = (h1?.textContent || "Расписание") + " — Гармония";
    if (h1 && (focusHeading || needsDetail && !refresh)) h1.focus({ preventScroll: true });
    focusHeading = false;
  } catch (error) {
    if (controller.signal.aborted || error.name === "AbortError") return;
    if (!quiet || [401, 403].includes(error.status)) {
      backgroundKey = null;
      side.replaceChildren();
      closeSheet();
      errorPanel(main, error, () => load({ refresh: true }));
    }
  }
}

async function refreshCount() {
  try {
    const data = await api("/admin/api/bookings?scope=pending");
    count(data.pending_count);
    const state = pathState();
    if (desktop.matches && state.tab === "schedule" && !state.card && !side.contains(document.activeElement)) {
      side.replaceChildren();
      renderQueue(data, state);
    }
  } catch (error) {
    if (error.status === 401 || error.status === 403) count(null);
  }
}

function editorFields(form) {
  const kind = form.elements.visit_type.value;
  const bath = $("#bath-fields");
  const cottage = $("#cottage-fields");
  bath.hidden = bath.disabled = kind === "cottage";
  cottage.hidden = cottage.disabled = kind === "bathhouse";
}

function clearLookup() {
  clearTimeout(lookupTimer);
  lookupRequest?.abort();
  const hint = $("#customer-lookup");
  hint.hidden = true;
  hint.replaceChildren();
}

function lookupCustomer(event) {
  const phone = event.target;
  const name = phone.form.elements.name;
  clearLookup();
  if (autofilledName && name.value === autofilledName) name.value = "";
  autofilledName = undefined;
  const value = phone.value.trim();
  if (!/^\+?[0-9 ()-]+$/.test(value) || !/^[78][0-9]{10}$/.test(value.replace(/\D/g, ""))) return;
  lookupTimer = setTimeout(async () => {
    const request = new AbortController();
    lookupRequest = request;
    try {
      const row = await api("/admin/api/customers/lookup?" + new URLSearchParams({ phone: value }),
        { signal: request.signal });
      if (!row || request.signal.aborted || !editor.open || phone.value.trim() !== value) return;
      if (!name.value.trim()) name.value = autofilledName = row.name;
      const messages = {
        blacklisted: "ЧС",
        vip: "Постоянник · визитов: " + row.visits_count + " · ср. чек " + customerAmount(row.avg_check),
      };
      const message = messages[row.status];
      if (!message && !row.admin_note) return;
      const hint = $("#customer-lookup");
      hint.className = "customer-alert " + row.status;
      hint.append(element("strong", message || "Пометка для администратора"));
      if (row.admin_note) hint.append(element("p", row.admin_note));
      hint.hidden = false;
    } catch {
      // A lookup failure leaves the manual booking editor available.
    }
  }, 250);
}

function openEditor(row, move = false) {
  const form = $("#editor-form");
  const state = pathState();
  const bath = row?.intervals?.bathhouse;
  const cottage = row?.intervals?.cottage;
  const today = lastCalendar?.today || lastDay?.today || "";
  const type = move ? (bath && cottage ? "joint" : cottage ? "cottage" : "bathhouse")
    : (row?.visit_type || state.resource);
  clearLookup();
  autofilledName = undefined;
  form.reset();
  $("#editor-error").hidden = true;
  for (const field of form.elements) field.removeAttribute("aria-invalid");
  $("#editor-title").textContent = move ? "Перенести визит" : "Ручная запись";
  $("#editor-current").hidden = !move;
  $("#editor-current").textContent = move ? "Сейчас: " + interval(row) : "";
  form.action = move ? "/admin/bookings/" + row.id : "/admin/manual";
  $("#visit-types").hidden = move;
  $("#manual-fields").hidden = $("#manual-fields").disabled = move;
  form.elements.visit_type.value = type;
  editorFields(form);
  const start = bath?.start || row?.start_at;
  form.elements.day.value = start?.slice(0, 10) || state.date || today;
  form.elements.time.value = clock(start);
  form.elements.hours.value = bath ? (Date.parse(bath.end) - Date.parse(bath.start)) / 3600000 : (row?.hours ?? 3);
  const arrival = cottage?.start?.slice(0, 10);
  form.elements.check_in_date.value = arrival || row?.check_in_date || state.date || today;
  if (arrival) form.elements.nights.value = Math.round((civilDate(cottage.end.slice(0, 10)) - civilDate(arrival)) / 86400000);
  const config = lastCalendar || lastDay;
  if (config) $("#cottage-hours").textContent = "Заезд " + config.check_in + ", выезд " + config.check_out;
  $("button[type=submit]", form).textContent = move ? "Перенести" : "Сохранить запись";
  editor.showModal();
}

function confirmAction(row, status) {
  const form = $("#status-form");
  const reject = status === "rejected";
  $("#confirmation-title").textContent = reject ? "Отклонить заявку?" : "Отменить бронь?";
  form.action = "/admin/bookings/" + row.id + "/status";
  form.dataset.status = status;
  $(".error", form).hidden = true;
  $("button[type=submit]", form).textContent = reject ? "Отклонить заявку" : "Отменить бронь";
  confirmation.showModal();
}

async function submit(control, path, fields, errorBox, form) {
  if (control.disabled || document.body.dataset.writing) return;
  const dialog = form?.closest("dialog");
  const text = control.textContent;
  const controls = [...(form || control.parentElement).querySelectorAll("button:not(:disabled)")];
  controls.forEach(button => { button.disabled = true; });
  document.body.dataset.writing = "true";
  control.textContent = "Сохраняем…";
  errorBox.hidden = true;
  if (form) for (const input of form.elements) input.removeAttribute("aria-invalid");
  try {
    const session = await api("/admin/api/session");
    const response = await api(path, { method: "POST", body: new URLSearchParams({ ...fields, csrf: session.csrf }) });
    const card = /^\/admin\/bookings\/([a-f0-9-]{36})$/.exec(response.path)?.[1];
    dialog?.close();
    const state = pathState();
    backgroundKey = null;
    panelKey = null;
    navigate(url(state, { card }));
  } catch (error) {
    const invalid = error.field === "start" ? form?.elements.time : form?.elements[error.field];
    if (error.status === 422 && invalid) {
      invalid.setAttribute("aria-invalid", "true");
      invalid.focus();
    }
    showError(errorBox, error, () => form ? form.requestSubmit() : control.click());
  } finally {
    controls.forEach(button => { button.disabled = false; });
    delete document.body.dataset.writing;
    control.textContent = text;
  }
}

$("#editor-form input[name=phone]").addEventListener("input", lookupCustomer);
$("#editor-form input[name=name]").addEventListener("input", () => { autofilledName = undefined; });
editor.addEventListener("close", clearLookup);
$("#visit-types").addEventListener("change", event => editorFields(event.target.form));
$("#editor-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  const { day, time, ...fields } = Object.fromEntries(new FormData(form));
  submit(event.submitter || $("button[type=submit]", form), new URL(form.action).pathname,
    day && time ? { ...fields, start: day + "T" + time } : fields, $("#editor-error"), form);
});
$("#status-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  submit(event.submitter || $("button[type=submit]", form), new URL(form.action).pathname,
    { status: form.dataset.status }, $(".error", form), form);
});
for (const dialog of [editor, confirmation]) {
  $("[data-close]", dialog).addEventListener("click", () => dialog.close());
  dialog.addEventListener("cancel", event => {
    if (document.body.dataset.writing) event.preventDefault();
  });
}
document.addEventListener("click", event => {
  const link = event.target.closest("a[data-crm], a[data-tab]");
  if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  if (!document.body.dataset.writing) navigate(link.pathname + link.search);
});
$("#manual").addEventListener("click", () => openEditor(null));
window.addEventListener("popstate", () => load());
sheet.addEventListener("cancel", event => {
  event.preventDefault();
  const state = pathState();
  if (!document.body.dataset.writing) navigate(url(state, state.card ? { card: undefined } : { customer: undefined }));
});
desktop.addEventListener("change", () => load());
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    if (!editor.open && !confirmation.open && !document.body.dataset.writing) {
      load({ refresh: true, quiet: true });
    } else {
      refreshCount();
    }
  }
});
window.setInterval(() => { if (!document.hidden) refreshCount(); }, 25000);
window.setInterval(placeClock, 30000);
load();
