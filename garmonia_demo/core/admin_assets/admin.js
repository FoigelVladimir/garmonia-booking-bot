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
const filters = { all: "Все", pending: "Ждут ответа", confirmed: "Подтверждены", manual: "Ручные", closed: "Отменены" };
const bookingSorts = { visit_asc: "Ближайшие визиты", created_desc: "Сначала новые", price_desc: "Сначала дорогие", price_asc: "Сначала дешёвые" };
const customerSorts = { last_visit_desc: "По последнему визиту", visits_desc: "По числу визитов", avg_check_desc: "По среднему чеку" };
const resourceFilters = { all: "Все", bathhouse: "Баня", cottage: "Коттедж", joint: "Баня + Коттедж" };
const periods = { all: "Все даты", today: "Сегодня", week: "Неделя", month: "Месяц", custom: "Период" };
const payments = { unpaid: "Не оплачено", deposit: "Аванс", paid: "Оплачено" };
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
let bookingQuery = "";
let bookingSearchTimer;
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
    customerSort: Object.hasOwn(customerSorts, query.get("customer_sort")) ? query.get("customer_sort") : "last_visit_desc",
    bookingSort: Object.hasOwn(bookingSorts, query.get("sort")) ? query.get("sort") : "visit_asc",
    bookingResource: Object.hasOwn(resourceFilters, query.get("visit_type")) ? query.get("visit_type") : "all",
    period: Object.hasOwn(periods, query.get("period")) ? query.get("period") : "all",
    dateFrom: /^\d{4}-\d{2}-\d{2}$/.test(query.get("date_from")) ? query.get("date_from") : "",
    dateTo: /^\d{4}-\d{2}-\d{2}$/.test(query.get("date_to")) ? query.get("date_to") : "",
    date: /^\d{4}-\d{2}-\d{2}$/.test(query.get("date")) ? query.get("date") : "",
    resource: query.get("resource") === "cottage" ? "cottage" : "bathhouse",
    month: /^\d{4}-(0[1-9]|1[0-2])$/.test(query.get("month")) ? query.get("month") : "",
    scope: Object.hasOwn(filters, scope) || ["active", "past"].includes(scope) ? scope : "all",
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
  if (next.customerSort !== "last_visit_desc") query.set("customer_sort", next.customerSort);
  if (next.bookingSort !== "visit_asc") query.set("sort", next.bookingSort);
  if (next.bookingResource !== "all") query.set("visit_type", next.bookingResource);
  if (next.period !== "all") query.set("period", next.period);
  if (next.dateFrom) query.set("date_from", next.dateFrom);
  if (next.dateTo) query.set("date_to", next.dateTo);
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

function appendPayment(target, status, className = "") {
  if (status === "deposit" || status === "paid") {
    target.append(badge(payments[status], "payment-label " + status + " " + className));
  }
}

function sortSelect(label, choices, selected, change) {
  const select = element("select", null, "sort-select");
  select.setAttribute("aria-label", label);
  for (const [value, caption] of Object.entries(choices)) {
    const option = element("option", caption);
    option.value = value;
    select.append(option);
  }
  select.value = selected;
  select.addEventListener("change", () => change(select.value));
  return select;
}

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
  const toolbar = element("div", null, "section-heading month-heading");
  const tools = element("div", null, "controls");
  const selectMonth = month => navigate(url(state, { month, card: undefined }));
  for (const [text, label, target] of [
    ["←", "Предыдущий месяц", addDay(data.first, -1)], ["→", "Следующий месяц", data.end],
  ]) {
    const arrow = button(text, () => selectMonth(target.slice(0, 7)), "month-arrow");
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
    if (day === data.today) {
      cell.classList.add("today");
      cell.setAttribute("aria-current", "date");
    }
    if (row) {
      cell.dataset.booking = row.booking_id;
      const joint = row.visit_type === "joint";
      cell.setAttribute("aria-label", [caption, labels[row.status], name, joint ? "Баня + Коттедж" : ""].filter(Boolean).join(", "));
      const weekday = civilDate(day).getUTCDay();
      if (weekday !== 1 && occupied.get(addDay(day, -1)) === row) {
        cell.classList.add("continues");
      } else {
        cell.append(element("span", name || (row.status === "held" ? "Холд" : "#" + row.public_number), "month-guest"));
        if (joint) cell.append(element("span", "+ Баня", "month-joint"));
        appendPayment(cell, row.payment_status, "month-payment");
      }
      if (weekday !== 0 && occupied.get(addDay(day, 1)) === row) cell.classList.add("continues-next");
    } else {
      cell.disabled = day < data.today;
      cell.setAttribute("aria-label", caption + (cell.disabled ? ", прошедшая дата" : ", свободно, создать запись"));
    }
    grid.append(cell);
  }
  const legend = element("div", null, "controls month-legend");
  legend.append(badge("Подтверждена / вручную", "confirmed"), badge("Ждёт ответа", "pending"), badge("Холд", "held"));
  section.append(toolbar, element("p", summary, "muted"), grid, legend);
  main.append(section);
}

function datePicker(data, selectDay) {
  const trigger = button("▦", () => {}, "calendar-picker");
  trigger.setAttribute("aria-label", "Выбрать дату");
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-expanded", "false");
  const picker = element("div", null, "date-popover");
  picker.popover = "auto";
  picker.setAttribute("role", "dialog");
  picker.setAttribute("aria-label", "Календарь расписания");
  let month = data.day.slice(0, 7) + "-01";
  function choose(day) {
    picker.hidePopover();
    selectDay(day);
  }
  function draw() {
    const start = civilDate(month);
    const toolbar = element("div", null, "section-heading");
    const move = (direction, label) => {
      const arrow = button(direction < 0 ? "←" : "→", () => {
        const next = civilDate(month);
        next.setUTCMonth(next.getUTCMonth() + direction);
        month = next.toISOString().slice(0, 10);
        draw();
        $(direction < 0 ? "button:first-child" : "button:last-child", picker).focus();
      });
      arrow.setAttribute("aria-label", label);
      arrow.disabled = direction < 0 ? month === "0002-01-01" : month === "9998-12-01";
      return arrow;
    };
    const name = element("strong", capital(monthHeading.format(start)));
    name.setAttribute("aria-live", "polite");
    toolbar.append(move(-1, "Предыдущий месяц"), name, move(1, "Следующий месяц"));
    const grid = element("div", null, "date-grid");
    for (const caption of ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]) grid.append(element("span", caption));
    for (let i = 0, first = weekStart(month); i < 42; i++) {
      const day = addDay(first, i);
      const cell = button(civilDate(day).getUTCDate(), () => choose(day));
      cell.setAttribute("aria-label", dateText(day));
      if (day === data.day) cell.setAttribute("aria-pressed", "true");
      if (day === data.today) cell.setAttribute("aria-current", "date");
      if (day.slice(0, 7) !== month.slice(0, 7)) cell.classList.add("outside-month");
      cell.disabled = day < "0002-01-01" || day > "9998-12-31";
      grid.append(cell);
    }
    picker.replaceChildren(toolbar, grid, button("Сегодня", () => choose(data.today)));
  }
  trigger.addEventListener("click", () => {
    if (picker.matches(":popover-open")) {
      picker.hidePopover();
      return;
    }
    month = data.day.slice(0, 7) + "-01";
    draw();
    picker.showPopover();
    const anchor = trigger.getBoundingClientRect();
    const left = Math.max(8, Math.min(anchor.right - picker.offsetWidth, innerWidth - picker.offsetWidth - 8));
    picker.style.left = left + "px";
    picker.style.top = Math.max(8, Math.min(anchor.bottom + 6, innerHeight - picker.offsetHeight - 8)) + "px";
    ($('[aria-pressed="true"]', picker) || $("button", picker)).focus();
  });
  picker.addEventListener("toggle", event => trigger.setAttribute("aria-expanded", String(event.newState === "open")));
  picker.addEventListener("keydown", event => {
    if (event.key === "Escape") {
      picker.hidePopover();
      trigger.focus();
    }
  });
  const wrapper = element("div");
  wrapper.append(trigger, picker);
  return wrapper;
}

function renderWeek(data, week) {
  const section = element("section", null, "surface calendar");
  const header = element("div", null, "section-heading");
  const title = element("h1", capital(dayHeading.format(civilDate(data.day))));
  title.tabIndex = -1;
  const tools = element("div", null, "controls");
  const selectDay = date => navigate(url(pathState(), { date, card: undefined }));
  if (data.day !== data.today) tools.append(button("Сегодня", () => selectDay(data.today)));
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
  tools.append(datePicker(data, selectDay), refresh);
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
  const visits = occupied.filter(entry => entry.id && entry.type !== "manual_cleaning" &&
    entry.start < gridEnd && entry.end > gridStart && entry.end > entry.start);
  const visitsCount = new Set(visits.map(entry => entry.id)).size;
  const hours = visits.reduce((sum, entry) =>
    sum + (Math.min(gridEnd, entry.end) - Math.max(gridStart, entry.start)) / 3600000, 0);
  const plural = new Intl.PluralRules("ru-RU").select(visitsCount);
  const summary = visitsCount
    ? visitsCount + " " + ({ one: "визит", few: "визита" }[plural] || "визитов") + " · " +
      hours.toLocaleString("ru-RU", { maximumFractionDigits: 2 }) + " ч"
    : occupied.length ? "Есть временный резерв или уборка" : "Свободный день";
  title.append(element("h2", "Баня"));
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
    if (entry.type === "manual_cleaning") {
      const time = clock(entry.start_at) + "–" + clock(entry.end_at);
      const block = button(null, () => openEditor(entry), "visit-buffer manual-cleaning");
      block.append(element("strong", time + " · Уборка"));
      if (entry.note) block.append(element("span", entry.note, "visit-description"));
      if (place(block, entry.start, entry.end, gridStart, gridEnd)) overlay.append(block);
      continue;
    }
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
      appendPayment(top, entry.payment_status);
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
  if (meta?.status === "vip") return badge("Постоянник" + (showCount && meta.visits_count > 0 ? " · " + meta.visits_count : ""), "vip");
  return null;
}

function appendBookingMeta(container, service, meta) {
  const tags = element("div", null, "booking-tags");
  tags.append(badge(services[service] || "Визит", "resource-badge"));
  const marker = customerBadge(meta, true);
  if (marker) tags.append(marker);
  container.append(tags);
  if (meta?.admin_note_preview) container.append(element("span", meta.admin_note_preview, "customer-preview muted"));
}

function customerAmount(value) {
  return value == null ? "—" : money.format(value / 100);
}

function renderCustomers(data, state) {
  let search = $("#customer-search", main);
  if (!search) {
    main.replaceChildren();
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
        history.replaceState({}, "", url(pathState(), { page: 0, customer: undefined }));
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
    const link = crmLink(text, url(state, { customerStatus: status, page: 0, customer: undefined }), "button");
    if (state.customerStatus === status) link.setAttribute("aria-current", "true");
    chips.append(link);
  }
  chips.append(sortSelect("Сортировка клиентов", customerSorts, state.customerSort,
    customerSort => navigate(url(state, { customerSort, page: 0 }))));
  const results = $("#customer-results", main);
  const list = element("ul", null, "results customer-list");
  for (const row of data.items) {
    const item = element("li");
    const link = crmLink(null, url(state, { customer: row.id, card: undefined }), "result");
    link.dataset.customer = row.id;
    const person = element("div");
    person.append(element("strong", row.name || "Без имени"), element("span", formatPhoneDisplay(row.phone), "muted"));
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
    if (state.page) pagination.append(crmLink("Назад", url(state, { page: state.page - 1, customer: undefined }), "button"));
    if (data.has_more) pagination.append(crmLink("Далее", url(state, { page: state.page + 1, customer: undefined }), "button"));
    results.append(pagination);
  }
}

function renderCustomerCard(row, state, target) {
  target.append(crmLink("← К клиентам", url(state, { customer: undefined }), "button customer-back"));
  const title = heading(row.name || "Без имени");
  const titleLine = element("div", null, "customer-profile-title");
  const marker = customerBadge(row) || badge("Обычный", "regular");
  titleLine.append(title, marker, button("+ Записать", () => openEditor(null, false, row), "primary"));
  target.append(titleLine);
  const contacts = element("div", null, "contact-tools");
  if (validPhone(row.phone)) {
    const phone = element("a", formatPhoneDisplay(row.phone), "phone");
    phone.href = "tel:" + row.phone;
    const copied = element("span", null, "muted");
    copied.setAttribute("role", "status");
    contacts.append(phone, copyPhone(row.phone, copied), ...messengerLinks(row.phone), copied);
  } else {
    contacts.append(element("strong", formatPhoneDisplay(row.phone), "phone"));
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
    appendPayment(values, visit.payment_status);
    link.append(info, values);
    item.append(link);
    list.append(item);
  }
  history.append(row.history.length ? list : element("p", "Заявок пока нет.", "muted"));
  target.append(history);
}

async function loadBookings(state, options) {
  const params = new URLSearchParams({ offset: state.page * 50 });
  if (state.tab === "pending") {
    params.set("scope", "pending");
  } else {
    if (["active", "past"].includes(state.scope)) params.set("scope", state.scope);
    else params.set("status", state.scope);
    params.set("visit_type", state.bookingResource);
    params.set("sort", state.bookingSort);
    if (bookingQuery) params.set("q", bookingQuery);
    if (state.dateFrom) params.set("date_from", state.dateFrom);
    if (state.dateTo) params.set("date_to", state.dateTo);
  }
  return api("/admin/api/bookings?" + params, options);
}

const bookingFilterDefaults = { scope: "all", bookingResource: "all", period: "all", dateFrom: "", dateTo: "" };

function activeBookingFilters(state) {
  const active = [];
  if (state.scope !== "all") active.push([filters[state.scope] || (state.scope === "active" ? "Активные" : "Прошедшие"), { scope: "all" }]);
  if (state.bookingResource !== "all") active.push([resourceFilters[state.bookingResource], { bookingResource: "all" }]);
  if (state.period !== "all" || state.dateFrom || state.dateTo) {
    const label = state.period === "custom" || state.period === "all"
      ? [state.dateFrom && "с " + state.dateFrom, state.dateTo && "по " + state.dateTo].filter(Boolean).join(" ") || "Период"
      : periods[state.period];
    active.push([label, { period: "all", dateFrom: "", dateTo: "" }]);
  }
  return active;
}

function applyBookingFilters(patch) {
  const state = pathState();
  const path = url(state, { ...patch, page: 0, card: undefined });
  if (path === location.pathname + location.search) return;
  history.pushState({}, "", path);
  load();
}

function positionBookingFilters(menu, trigger) {
  const viewport = document.documentElement;
  const rect = trigger.getBoundingClientRect();
  const width = Math.min(360, viewport.clientWidth - 16);
  menu.style.left = Math.max(8, Math.min(rect.right - width, viewport.clientWidth - width - 8)) + "px";
  const below = viewport.clientHeight - rect.bottom;
  const above = rect.top;
  menu.style.top = below >= 360 || below >= above ? Math.max(8, rect.bottom + 6) + "px" : "auto";
  menu.style.bottom = menu.style.top === "auto" ? Math.max(8, viewport.clientHeight - rect.top + 6) + "px" : "auto";
  menu.style.maxHeight = Math.max(0, Math.min(viewport.clientHeight - 16,
    (menu.style.top === "auto" ? above : below) - 14)) + "px";
}

function repositionOpenBookingFilters() {
  const menu = $("#booking-filter-menu:popover-open", main);
  if (menu) positionBookingFilters(menu, $(".booking-filter-trigger", main));
}

window.addEventListener("resize", repositionOpenBookingFilters);
window.addEventListener("scroll", repositionOpenBookingFilters, { passive: true });

function bookingFilters(state, today) {
  let chips = $("#booking-filters", main);
  if (!chips) {
    const controls = element("section", null, "surface");
    const search = element("input");
    search.type = "search";
    search.placeholder = "#номер, имя или телефон";
    search.setAttribute("aria-label", search.placeholder);
    search.maxLength = 160;
    search.value = bookingQuery;
    search.addEventListener("input", () => {
      clearTimeout(bookingSearchTimer);
      bookingSearchTimer = setTimeout(() => {
        if (!search.isConnected || pathState().tab !== "all") return;
        bookingQuery = search.value.trim();
        history.replaceState({}, "", url(pathState(), { page: 0 }));
        load();
      }, 250);
    });
    const top = element("div", null, "booking-filter-top");
    const menu = element("div", null, "date-popover booking-filter-popover");
    menu.id = "booking-filter-menu";
    menu.popover = "auto";
    menu.setAttribute("role", "group");
    menu.setAttribute("aria-label", "Фильтры заявок");
    const trigger = element("button", null, "booking-filter-trigger");
    trigger.type = "button";
    trigger.setAttribute("popovertarget", menu.id);
    trigger.append(staticIcon("filter"), document.createTextNode("Фильтры"), element("span", null, "count"));
    const sort = sortSelect("Сортировка заявок", bookingSorts, state.bookingSort,
      bookingSort => navigate(url(pathState(), { bookingSort, page: 0, card: undefined })));
    chips = element("div", null, "stack");
    chips.id = "booking-filters";
    const footer = element("footer");
    footer.append(button("Сбросить всё", () => applyBookingFilters(bookingFilterDefaults), "quiet"),
      button("Готово", () => { menu.hidePopover(); trigger.focus(); }, "primary"));
    menu.append(chips, footer);
    menu.addEventListener("beforetoggle", event => {
      if (event.newState === "open") positionBookingFilters(menu, trigger);
    });
    top.append(search, trigger, sort);
    controls.append(top, menu);
    main.replaceChildren(controls);
  }
  $(".booking-filter-top select", main).value = state.bookingSort;
  const counter = $(".booking-filter-trigger .count", main);
  const activeCount = activeBookingFilters(state).length;
  counter.hidden = activeCount === 0;
  counter.textContent = activeCount;

  function group(label, choices, current, patch) {
    const group = element("fieldset");
    group.append(element("legend", label));
    const options = element("div", null, "controls");
    for (const [key, name] of Object.entries(choices)) {
      const chip = button(name, () => applyBookingFilters(patch(key)), "button");
      chip.dataset.filterOption = label + key;
      chip.setAttribute("aria-pressed", String(key === current));
      options.append(chip);
    }
    group.append(options);
    return group;
  }
  function periodDates(period) {
    if (period === "custom") return { period };
    if (period === "all") return { period, dateFrom: "", dateTo: "" };
    if (period === "today") return { period, dateFrom: today, dateTo: today };
    if (period === "week") return { period, dateFrom: weekStart(today), dateTo: addDay(weekStart(today), 6) };
    const first = today.slice(0, 7) + "-01";
    return { period, dateFrom: first, dateTo: addDay(addDay(first, 32).slice(0, 7) + "-01", -1) };
  }

  const focused = chips.contains(document.activeElement) ? document.activeElement : null;
  const datePeriod = group("Период", periods, state.period, periodDates);
  if (state.period === "custom") {
    const range = element("div", null, "booking-range");
    for (const [field, caption] of [["dateFrom", "С"], ["dateTo", "По"]]) {
      const label = element("label", caption);
      const input = element("input");
      input.type = "date";
      input.name = field;
      input.value = state[field];
      label.append(input);
      range.append(label);
    }
    range.addEventListener("change", () => {
      const dateFrom = $('input[name="dateFrom"]', range).value;
      const end = $('input[name="dateTo"]', range);
      if (dateFrom && end.value && dateFrom > end.value) {
        end.setCustomValidity("Дата окончания должна быть не раньше начала.");
        end.reportValidity();
        end.setCustomValidity("");
        return;
      }
      applyBookingFilters({ dateFrom, dateTo: end.value });
    });
    datePeriod.append(range);
  }
  chips.replaceChildren(
    group("Статус", filters, state.scope, scope => ({ scope })),
    group("Объект", resourceFilters, state.bookingResource, bookingResource => ({ bookingResource })),
    datePeriod,
  );
  if (focused) {
    const replacement = Array.from(chips.querySelectorAll("button,input")).find(item =>
      focused.name ? item.name === focused.name : item.dataset.filterOption === focused.dataset.filterOption);
    replacement?.focus({ preventScroll: true });
  }
}

function renderList(data, state) {
  count(data.pending_count);
  if (state.tab === "all") bookingFilters(state, data.today);
  else main.replaceChildren();
  const content = element("section", null, "surface stack");
  content.id = "booking-results";
  content.setAttribute("aria-live", "polite");
  const results = element("ul", null, "results");
  if (state.tab === "all") {
    const summary = element("div", null, "section-heading booking-summary");
    const count = data.summary.count;
    const noun = { one: "заявка", few: "заявки" }[new Intl.PluralRules("ru-RU").select(count)] || "заявок";
    summary.append(element("p", "Показано: " + count + " " + noun + " · " + money.format(data.summary.total_amount / 100)));
    const selected = activeBookingFilters(state);
    if (selected.length) {
      const tags = element("div", null, "controls booking-filter-tags");
      for (const [label, patch] of selected) {
        const tag = button(label + " ×", () => applyBookingFilters(patch), "badge");
        tag.setAttribute("aria-label", "Снять фильтр: " + label);
        tags.append(tag);
      }
      summary.append(tags);
    }
    if (bookingQuery || state.bookingSort !== "visit_asc") {
      summary.append(button("Сбросить поиск и сортировку", () => {
        bookingQuery = "";
        $('input[type="search"]', main).value = "";
        history.replaceState({}, "", url(pathState(), { bookingSort: "visit_asc", page: 0, card: undefined }));
        load();
      }, "quiet"));
    }
    content.append(summary);
  }
  for (const row of data.items) {
    const li = element("li");
    const link = crmLink(null, url(state, { card: row.id }), "result");
    const text = element("div");
    text.append(element("strong", "#" + row.public_number + " · " + (row.name || services[row.service] || "Запись")),
      element("span", interval(row), "muted"));
    appendBookingMeta(text, row.service, row.customer_meta);
    const values = element("div", null, "booking-values");
    values.append(element("strong", row.total_amount == null ? "Уточняется" : money.format(row.total_amount / 100), "money"),
      badge(labels[row.status], row.status + " booking-status"));
    appendPayment(values, row.payment_status);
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
  const previous = $("#booking-results", main);
  if (previous) previous.replaceWith(content);
  else main.append(content);
}

function detailSection(title) {
  const section = element("section", null, "surface detail");
  section.append(element("h2", title));
  return section;
}

function pricingEditor(row) {
  const section = element("div", null, "stack booking-pricing");
  const headline = element("div", null, "actions");
  const amount = row.total_amount == null ? "Стоимость уточняется" : "Итого " + money.format(row.total_amount / 100);
  headline.append(element("strong", amount));
  section.append(headline);
  if (row.public_number == null) return section;

  const form = element("form", null, "stack");
  form.hidden = true;
  const priceLabel = element("label", "Сумма, ₽");
  const price = element("input");
  price.type = "number";
  price.name = "total_price";
  price.min = "0";
  price.max = "1000000";
  price.step = "100";
  price.required = true;
  priceLabel.append(price);
  const noteLabel = element("label", "Заметка администратора");
  const note = element("textarea");
  note.name = "admin_note";
  note.rows = 2;
  note.maxLength = 500;
  noteLabel.append(note);
  const error = element("div", null, "error");
  error.hidden = true;
  error.setAttribute("role", "alert");

  const edit = button("Изменить сумму", () => {
    price.value = row.total_amount == null ? "" : String(row.total_amount / 100);
    note.value = row.admin_note || "";
    error.hidden = true;
    form.hidden = false;
    edit.setAttribute("aria-expanded", "true");
    price.focus();
  }, "quiet");
  edit.setAttribute("aria-expanded", "false");
  headline.append(edit);
  const actions = element("div", null, "actions");
  const save = element("button", "Сохранить", "primary");
  save.type = "submit";
  const cancel = button("Отмена", () => {
    form.hidden = true;
    edit.setAttribute("aria-expanded", "false");
    edit.focus();
  }, "quiet");
  actions.append(save, cancel);
  form.append(priceLabel, noteLabel, error, actions);
  // The spinner steps by 100 ₽. Manual input may preserve an exact amount.
  form.noValidate = true;
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (document.body.dataset.writing) return;
    if (!/^\d+(?:\.\d{1,2})?$/.test(price.value) || price.valueAsNumber > 1000000) {
      showError(error, { status: 422, field: "total_price", message: "Введите сумму от 0 до 1 000 000 ₽." });
      price.focus();
      return;
    }
    document.body.dataset.writing = "true";
    save.disabled = cancel.disabled = edit.disabled = price.disabled = note.disabled = true;
    error.hidden = true;
    try {
      const session = await api("/admin/api/session");
      await api("/admin/api/bookings/" + row.id + "/pricing", {
        method: "PATCH",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf },
        body: JSON.stringify({ total_price: Math.round(price.valueAsNumber * 100), admin_note: note.value }),
      });
      await load({ refresh: true });
      $(".booking-pricing button")?.focus({ preventScroll: true });
    } catch (failure) {
      showError(error, failure, () => form.requestSubmit());
    } finally {
      save.disabled = cancel.disabled = edit.disabled = price.disabled = note.disabled = false;
      delete document.body.dataset.writing;
    }
  });
  section.append(form);
  return section;
}

function bookingHistory(events) {
  const section = detailSection("История");
  if (!events.length) {
    section.append(element("p", "Действий пока нет.", "muted"));
    return section;
  }
  const actors = { admin: "Администратор", guest: "Гость", system: "Система" };
  const list = element("ol", null, "booking-history");
  const items = events.map(event => {
    const item = element("li");
    item.append(element("time", dateTime(event.created_at)), element("span", actors[event.actor] || event.actor),
      element("span", event.summary));
    return item;
  });
  items.slice(5).forEach(item => { item.hidden = true; });
  list.append(...items);
  section.append(list);
  if (items.length > 5) {
    const toggle = button("Показать все", () => {
      const expanded = toggle.getAttribute("aria-expanded") === "true";
      toggle.setAttribute("aria-expanded", String(!expanded));
      toggle.textContent = expanded ? "Показать все" : "Свернуть";
      items.slice(5).forEach(item => { item.hidden = expanded; });
    }, "quiet");
    toggle.setAttribute("aria-expanded", "false");
    section.append(toggle);
  }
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
    const phone = element("a", formatPhoneDisplay(row.phone), "phone");
    phone.href = "tel:" + row.phone;
    const copied = element("p", null, "muted notice");
    copied.setAttribute("role", "status");
    tools.append(phone, copyPhone(row.phone, copied), ...messengerLinks(row.phone));
    contact.append(tools, copied);
  } else {
    contact.append(element("p", formatPhoneDisplay(row.phone) || "Телефон не указан", "muted"));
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
  visit.append(pricingEditor(row));
  if (row.prepay_amount != null) {
    visit.append(element("p", "Предоплата " + money.format(row.prepay_amount / 100), "muted"));
  } else if (row.status !== "manual") {
    visit.append(element("p", "Предоплата согласуется с администратором.", "muted"));
  }
  target.append(visit);
  if (row.public_number != null) {
    target.append(paymentEditor(row), copySummary(row));
  }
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
  target.append(bookingHistory(row.events || []));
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
      element("span", "#" + row.public_number + " · " + interval(row), "muted"));
    const values = element("div", null, "booking-values");
    appendBookingMeta(info, row.service, row.customer_meta);
    values.append(element("span", row.total_amount == null ? "Уточняется" : money.format(row.total_amount / 100), "money"),
      element("span", "Открыть →", "queue-open"));
    appendPayment(values, row.payment_status);
    link.append(info, values);
    item.append(link);
    if (validPhone(row.phone)) {
      const phone = element("a", "Позвонить", "button");
      phone.href = "tel:" + row.phone;
      const tools = element("div", null, "queue-tools");
      const copied = element("span", null, "muted");
      copied.setAttribute("role", "status");
      tools.append(phone, copyPhone(row.phone, copied), ...messengerLinks(row.phone, true), copied);
      item.append(tools);
    }
    list.append(item);
  }
  side.append(list);
  if (data.pending_count > 6) side.append(crmLink("Вся очередь", url(state, { tab: "pending", page: 0 }), "button"));
}

function validPhone(phone) {
  return /^\+7\d{10}$/.test(phone || "");
}

function formatPhoneDisplay(phone) {
  return phone?.replace(/^\+7(\d{3})(\d{3})(\d{2})(\d{2})$/, "+7 ($1) $2-$3-$4");
}

const iconPaths = {
  filter: "M3 6h8a2 2 0 0 0 4 0h6V4h-6a2 2 0 0 0-4 0H3zm0 7h4a2 2 0 0 0 4 0h10v-2H11a2 2 0 0 0-4 0H3zm0 7h11a2 2 0 0 0 4 0h3v-2h-3a2 2 0 0 0-4 0H3z",
  telegram: "M21.7 3.1 2.4 10.5c-1 .4-1 1 .8 1.5l4.9 1.5 1.9 5.9c.2.6.4.8.8.8.4 0 .7-.2 1-.5l2.4-2.3 4.9 3.6c.9.5 1.5.2 1.7-.8l3.1-15.6c.3-1.3-.5-1.9-2.2-1.5zM9 13l10-6.2c.5-.3.8 0 .4.3l-8.2 7.5-.3 3.6z",
  whatsapp: "M12 2a10 10 0 0 0-8.7 14.9L2 22l5.2-1.3A10 10 0 1 0 12 2zm0 18a8 8 0 0 1-4-1.1l-.4-.2-2.8.7.7-2.7-.2-.4A8 8 0 1 1 12 20zm4.4-6.1c-.2-.1-1.4-.7-1.6-.7-.2-.1-.4-.1-.5.1l-.8 1c-.1.2-.3.2-.5.1-1.4-.6-2.4-1.5-3.1-2.7-.2-.3 0-.4.1-.5l.5-.6c.1-.2.1-.3 0-.5l-.7-1.7c-.2-.4-.3-.4-.5-.4h-.5c-.2 0-.4.1-.6.3-.2.2-.8.8-.8 1.9s.8 2.2.9 2.4c.1.1 1.6 2.5 4 3.5 1 .4 1.8.6 2.4.5.7-.1 1.4-.6 1.6-1.1.2-.5.2-.9.1-1z",
};

function staticIcon(name) {
  const namespace = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(namespace, "svg");
  for (const [attr, value] of Object.entries({ viewBox: "0 0 24 24", width: "16", height: "16",
    fill: "currentColor", "aria-hidden": "true", focusable: "false" })) {
    icon.setAttribute(attr, value);
  }
  const path = document.createElementNS(namespace, "path");
  path.setAttribute("d", iconPaths[name]);
  icon.append(path);
  return icon;
}

function messengerLinks(phone, compact = false) {
  if (!validPhone(phone)) return [];
  const digits = phone.replace(/\D/g, "");
  return [["Telegram", "telegram", "https://t.me/+"], ["WhatsApp", "whatsapp", "https://wa.me/"]].map(([label, icon, prefix]) => {
    const link = element("a", compact ? null : label, "button messenger messenger-" + icon);
    if (compact) link.classList.add("icon-only");
    link.prepend(staticIcon(icon));
    link.title = "Написать в " + label;
    link.setAttribute("aria-label", link.title);
    link.href = prefix + digits;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    return link;
  });
}

function paymentEditor(row) {
  const section = detailSection("Оплата");
  const choices = element("div", null, "segments payment-controls");
  choices.setAttribute("role", "group");
  choices.setAttribute("aria-label", "Статус оплаты");
  const error = element("div", null, "error");
  error.hidden = true;
  error.setAttribute("role", "alert");
  for (const [status, caption] of Object.entries(payments)) {
    const option = button(caption, async () => {
      if (document.body.dataset.writing || status === row.payment_status) return;
      document.body.dataset.writing = "true";
      const controls = [...choices.querySelectorAll("button")];
      controls.forEach(control => { control.disabled = true; });
      error.hidden = true;
      try {
        const session = await api("/admin/api/session");
        const result = await api("/admin/api/bookings/" + row.id + "/payment", {
          method: "PATCH",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf },
          body: JSON.stringify({ payment_status: status }),
        });
        row.payment_status = result.payment_status;
        controls.forEach(control => control.setAttribute("aria-pressed", String(control.value === row.payment_status)));
        await load({ refresh: true });
      } catch (err) {
        showError(error, err, () => option.click());
      } finally {
        controls.forEach(control => { control.disabled = false; });
        delete document.body.dataset.writing;
      }
    });
    option.value = status;
    option.setAttribute("aria-pressed", String(status === (row.payment_status || "unpaid")));
    choices.append(option);
  }
  section.append(choices, error);
  return section;
}

function bookingSummary(row) {
  const lines = ["Гармония · #" + row.public_number];
  const bath = row.intervals.bathhouse;
  const cottage = row.intervals.cottage;
  if (bath) lines.push("Баня" + (row.guest_count ? " · гостей: " + row.guest_count : "") +
    " · " + interval({ start_at: bath.start, end_at: bath.end }));
  if (cottage) {
    const nights = Math.round((civilDate(cottage.end.slice(0, 10)) - civilDate(cottage.start.slice(0, 10))) / 86400000);
    lines.push("Коттедж · ночей: " + nights + (row.cottage_guests ? " · гостей: " + row.cottage_guests : ""),
      "Заезд " + dateTime(cottage.start) + " · выезд " + dateTime(cottage.end));
  }
  if (!bath && !cottage) lines.push(services[row.service] + " · " + interval(row));
  lines.push("Сумма: " + (row.total_amount == null ? "уточняется" : customerAmount(row.total_amount)));
  if (row.prepay_amount != null) lines.push("Аванс по заявке: " + customerAmount(row.prepay_amount));
  if (row.payment_status) lines.push("Оплата: " + payments[row.payment_status]);
  return lines.join("\n");
}

async function writeClipboard(text) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const field = element("textarea", text, "clipboard-fallback");
    field.value = text;
    const focused = document.activeElement;
    (focused.closest("dialog") || document.body).append(field);
    try {
      field.select();
      if (!document.execCommand("copy")) throw new Error("Копирование недоступно");
    } finally {
      field.remove();
      focused.focus();
    }
  }
}

function copySummary(row) {
  let timer;
  const label = "Скопировать сводку";
  const copy = button(label, async () => {
    clearTimeout(timer);
    try {
      await writeClipboard(bookingSummary(row));
      copy.textContent = "Скопировано ✓";
    } catch {
      copy.textContent = "Не удалось скопировать";
    }
    timer = setTimeout(() => { copy.textContent = label; }, 1500);
  }, "copy-summary");
  return copy;
}

function copyPhone(phone, feedback) {
  return button("Скопировать номер", async () => {
    try {
      await writeClipboard(phone);
      feedback.textContent = "Скопировано";
    } catch {
      feedback.textContent = "Копирование недоступно.";
    }
  });
}

function routeLinks(state) {
  $("#manual").hidden = state.tab !== "schedule";
  const toolbar = $("#schedule-toolbar");
  toolbar.hidden = state.tab !== "schedule";
  if (!toolbar.hidden) {
    const tabs = resourceTabs(state);
    if (!toolbar.firstChild?.isEqualNode(tabs)) toolbar.replaceChildren(tabs);
  }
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
  if (state.tab !== "schedule" && !(customerTab && $("#customer-results", main))) side.hidden = true;
  if (!(state.card || state.customer) || desktop.matches && (state.tab === "schedule" || customerTab)) closeSheet();
  routeLinks(state);

  try {
    let record;
    if (state.card && state.tab === "schedule" && (state.resource === "cottage" ? !state.month : !state.date)) {
      record = await api("/admin/api/bookings/" + state.card, options).catch(error => ({ error }));
      if (controller.signal.aborted) return;
      if (state.resource === "cottage") state.month = record.intervals?.cottage?.start.slice(0, 7) || "";
      else state.date = record.intervals?.bathhouse?.start.slice(0, 10) || record.visit_day || "";
    }
    const listKey = () => JSON.stringify([state.tab, state.resource, state.date, state.month, state.scope, state.page,
      state.tab === "all" ? [bookingQuery, state.bookingResource, state.bookingSort, state.period, state.dateFrom, state.dateTo] : null]);
    const key = customerTab ? JSON.stringify([state.tab, state.customerStatus, customerQuery, state.page, state.customerSort]) : listKey();
    const needsBackground = refresh || backgroundKey !== key;
    const pending = state.tab === "schedule" && (needsBackground || !state.card || refresh)
      ? api("/admin/api/bookings?scope=pending", options).catch(error => ({ error })) : null;

    if (needsBackground) {
      if (customerTab) {
        const params = new URLSearchParams({ q: customerQuery, status: state.customerStatus, offset: state.page * 50, sort: state.customerSort });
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
        const data = await loadBookings(state, options);
        if (controller.signal.aborted) return;
        renderList(data, state);
      }
      backgroundKey = customerTab ? key : listKey();
    }
    const firstCustomer = customerTab && $("#customer-results [data-customer]", main)?.dataset.customer;
    const autoCustomer = customerTab && desktop.matches && !state.customer && firstCustomer;
    if (customerTab && desktop.matches) state.customer = firstCustomer ? state.customer || firstCustomer : undefined;
    const selected = state.card || state.customer;
    const showSide = desktop.matches && (state.tab === "schedule" || customerTab && firstCustomer);
    const showSheet = selected && !showSide;
    if (!showSheet) closeSheet();
    side.hidden = !showSide;
    const panel = showSide ? side : sheet;
    const detailKey = selected ? (state.card ? "booking|" : "customer|") + selected + (showSide ? "|side" : "|sheet") : null;
    const hasEdits = quiet && $(".customer-form[data-dirty='true']", panel);
    const needsDetail = detailKey && (panelKey !== detailKey || refresh && !hasEdits);
    highlight(state);
    if (needsDetail) {
      const path = "/admin/api/" + (state.card ? "bookings/" : "customers/") + selected;
      const row = record || await api(path, options).catch(error => ({ error }));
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
      if (customerTab) side.replaceChildren();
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
    const tabTitle = { schedule: "Расписание", customers: "Клиенты", pending: "Ждут ответа", all: "Все заявки" };
    document.title = (h1?.textContent || tabTitle[state.tab]) + " — Гармония";
    if (h1 && !autoCustomer && (focusHeading || needsDetail && !refresh)) h1.focus({ preventScroll: true });
    focusHeading = false;
  } catch (error) {
    if (controller.signal.aborted || error.name === "AbortError") return;
    if (!quiet || [401, 403].includes(error.status)) {
      backgroundKey = null;
      side.replaceChildren();
      if (customerTab) side.hidden = true;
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
  const cleaning = form.elements.editor_mode.value === "cleaning";
  const move = form.dataset.move === "true";
  const manual = $("#manual-fields");
  const visit = $("#visit-types");
  const cleaningFields = $("#cleaning-fields");
  cleaningFields.hidden = cleaningFields.disabled = !cleaning;
  visit.hidden = move || cleaning;
  visit.disabled = cleaning;
  manual.hidden = manual.disabled = move || cleaning;
  const kind = form.elements.visit_type.value;
  const bath = $("#bath-fields");
  const cottage = $("#cottage-fields");
  bath.hidden = bath.disabled = cleaning || kind === "cottage";
  cottage.hidden = cottage.disabled = cleaning || kind === "bathhouse";
  $("#editor-title").textContent = move ? "Перенести визит" : cleaning ? "Уборка бани" : "Ручная запись";
  $("button[type=submit]", form).textContent = move ? "Перенести" : cleaning ? "Сохранить уборку" : "Сохранить запись";
  if (cleaning) clearLookup();
}

function clearLookup() {
  clearTimeout(lookupTimer);
  lookupRequest?.abort();
  const hint = $("#customer-lookup");
  hint.hidden = true;
  hint.replaceChildren();
}

function showCustomerHint(row) {
  const marker = customerBadge(row, true);
  if (!marker && !row.admin_note) return;
  const hint = $("#customer-lookup");
  hint.className = "customer-alert " + row.status;
  hint.replaceChildren(marker || element("strong", "Пометка для администратора"));
  if (row.admin_note) hint.append(element("p", row.admin_note));
  hint.hidden = false;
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
      showCustomerHint(row);
    } catch {
      // A lookup failure leaves the manual booking editor available.
    }
  }, 250);
}

function openEditor(row, move = false, customer = null) {
  const form = $("#editor-form");
  const state = pathState();
  const bath = row?.intervals?.bathhouse;
  const cottage = row?.intervals?.cottage;
  const today = lastCalendar?.today || lastDay?.today || "";
  const type = move ? (bath && cottage ? "joint" : cottage ? "cottage" : "bathhouse")
    : (row?.visit_type || state.resource);
  const cleaning = row?.type === "manual_cleaning";
  clearLookup();
  autofilledName = undefined;
  form.reset();
  $("#editor-error").hidden = true;
  for (const field of form.elements) field.removeAttribute("aria-invalid");
  form.dataset.move = String(move);
  form.dataset.cleaningId = cleaning ? row.id : "";
  form.elements.editor_mode.value = cleaning ? "cleaning" : "booking";
  $("#editor-modes").hidden = move || cleaning;
  $("#cleaning-delete-confirm").hidden = true;
  const remove = $("#cleaning-delete");
  remove.hidden = !cleaning;
  remove.textContent = "Удалить уборку";
  $("#editor-current").hidden = !move;
  $("#editor-current").textContent = move ? "Сейчас: " + interval(row) : "";
  form.action = move ? "/admin/bookings/" + row.id : "/admin/manual";
  form.elements.visit_type.value = type;
  editorFields(form);
  const start = bath?.start || row?.start_at;
  form.elements.day.value = start?.slice(0, 10) || state.date || today;
  form.elements.time.value = clock(start);
  form.elements.cleaning_date.value = form.elements.day.value;
  form.elements.cleaning_time.value = form.elements.time.value;
  if (cleaning) {
    form.elements.duration_minutes.value = (Date.parse(row.end_at) - Date.parse(row.start_at)) / 60000;
    form.elements.note.value = row.note || "";
  }
  form.elements.hours.value = bath ? (Date.parse(bath.end) - Date.parse(bath.start)) / 3600000 : (row?.hours ?? 3);
  const arrival = cottage?.start?.slice(0, 10);
  form.elements.check_in_date.value = arrival || row?.check_in_date || state.date || today;
  if (arrival) form.elements.nights.value = Math.round((civilDate(cottage.end.slice(0, 10)) - civilDate(arrival)) / 86400000);
  const config = lastCalendar || lastDay;
  if (config) $("#cottage-hours").textContent = "Заезд " + config.check_in + ", выезд " + config.check_out;
  if (customer) {
    form.elements.name.value = autofilledName = customer.name || "";
    form.elements.phone.value = customer.phone || "";
    showCustomerHint(customer);
  }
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

async function submit(control, path, fields, errorBox, form, method = "POST") {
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
    const cleaning = path.startsWith("/admin/api/cleanings");
    const request = cleaning ? { method, headers: { "Content-Type": "application/json", "X-CSRF-Token": session.csrf },
      body: method === "DELETE" ? undefined : JSON.stringify(fields) }
      : { method, body: new URLSearchParams({ ...fields, csrf: session.csrf }) };
    const response = await api(path, request);
    const card = /^\/admin\/bookings\/([a-f0-9-]{36})$/.exec(response.path)?.[1];
    dialog?.close();
    const state = pathState();
    backgroundKey = null;
    panelKey = null;
    navigate(url(state, cleaning ? { resource: "bathhouse", date: fields.date || state.date, card } : { card }));
  } catch (error) {
    const field = { start: "time", start_time: "cleaning_time" }[error.field] || error.field;
    const invalid = form?.elements[field];
    if (error.status === 422 && invalid) {
      invalid.setAttribute("aria-invalid", "true");
      invalid.focus();
    }
    showError(errorBox, error, () => form && method !== "DELETE" ? form.requestSubmit() : control.click());
  } finally {
    controls.forEach(button => { button.disabled = false; });
    delete document.body.dataset.writing;
    control.textContent = text;
  }
}

$("#logout").addEventListener("click", async event => {
  const control = event.currentTarget;
  const error = $("#logout-error");
  control.disabled = true;
  error.hidden = true;
  try {
    const session = await api("/admin/api/session");
    const result = await api("/admin/logout", { method: "POST", headers: { "X-CSRF-Token": session.csrf } });
    location.assign(result.path);
  } catch (failure) {
    showError(error, failure, () => control.click());
    control.disabled = false;
  }
});

$("#editor-form input[name=phone]").addEventListener("input", lookupCustomer);
$("#editor-form input[name=name]").addEventListener("input", () => { autofilledName = undefined; });
editor.addEventListener("close", clearLookup);
$("#visit-types").addEventListener("change", event => editorFields(event.target.form));
$("#editor-modes").addEventListener("change", event => {
  const form = event.target.form;
  if (form.elements.editor_mode.value === "cleaning") {
    form.elements.cleaning_date.value = form.elements.day.value;
    form.elements.cleaning_time.value = form.elements.time.value;
  }
  $("#editor-error").hidden = true;
  editorFields(form);
});
for (const chip of document.querySelectorAll("[data-minutes]")) {
  chip.addEventListener("click", () => { chip.form.elements.duration_minutes.value = chip.dataset.minutes; });
}
$("#cleaning-delete").addEventListener("click", event => {
  const control = event.currentTarget;
  const prompt = $("#cleaning-delete-confirm");
  if (prompt.hidden) {
    prompt.hidden = false;
    control.textContent = "Да, удалить";
    return;
  }
  submit(control, "/admin/api/cleanings/" + control.form.dataset.cleaningId, {},
    $("#editor-error"), control.form, "DELETE");
});
$("#editor-form").addEventListener("submit", event => {
  event.preventDefault();
  const form = event.currentTarget;
  const control = event.submitter || $("button[type=submit]", form);
  if (form.elements.editor_mode.value === "cleaning") {
    const id = form.dataset.cleaningId;
    const { cleaning_date, cleaning_time, duration_minutes, note } = form.elements;
    submit(control, "/admin/api/cleanings" + (id ? "/" + id : ""), {
      date: cleaning_date.value, start_time: cleaning_time.value,
      duration_minutes: duration_minutes.valueAsNumber, note: note.value,
    }, $("#editor-error"), form, id ? "PATCH" : "POST");
    return;
  }
  const { day, time, editor_mode, ...fields } = Object.fromEntries(new FormData(form));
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
