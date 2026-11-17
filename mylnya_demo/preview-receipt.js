function renderReceiptItems(ticket, entries) {
  // The first entry is the rental, already shown in the visit header.
  const addOns = entries.slice(1);
  const list = el(ticket, "ul", null, "receipt-items");
  list.setAttribute("aria-label", "Дополнительные услуги");
  if (addOns.length > 6) list.tabIndex = 0;
  addOns.forEach(([label, value]) => {
    const row = el(list, "li", null, "receipt-add-on");
    el(row, "span", label, "receipt-item-name");
    el(row, "strong", value);
  });
}

function layoutReceipt(footer, cost) {
  const ticket = root.querySelector(".ticket");
  const [head, day, list, gifts, oldTotal] = ticket.children;
  const [, , , start, duration, guests] = state;
  const fullDate = dayName();
  const dateLabel = shortVisitDate();
  const hours = clock(start) + "–" + clock(start + duration);
  const guestLabel = guests === 1 ? "гость" : guests <= 4 ? "гостя" : "гостей";
  const visit = el(ticket, "div", null, "receipt-visit");
  el(visit, "span", "⌂", "receipt-icon").setAttribute("aria-hidden", "true");
  const description = el(visit, "div", null, "receipt-description");
  el(description, "strong", state[0] === 2 ? halls[state[0]] : "Зал «" + halls[state[0]] + "»");
  const modeLabel = state[1] ? "без топки" : "с парной";
  el(description, "small", dateLabel + " • " + hours + " • " + guests + "\u00a0" + guestLabel + " • " + modeLabel).title = fullDate;
  const rental = el(visit, "div", null, "receipt-amount");
  el(rental, "strong", money(cost.rent));
  el(rental, "small", "за " + duration + " ч");
  head.replaceWith(visit);
  day.remove();
  oldTotal.remove();

  if (!list.childElementCount) list.remove();

  const discounts = Array.from(gifts.children).slice(2);
  gifts.replaceChildren();
  gifts.className = "receipt-gifts";
  const gift = el(gifts, "div", null, "receipt-gift");
  const giftLabel = el(gift, "div", null, "receipt-description");
  giftLabel.append(outlineIcon("gift", 16));
  el(giftLabel, "strong", "Травяной чай в подарок");
  el(gift, "strong", money(0), "receipt-amount");
  if (discounts.length) el(gifts, "div", null, "receipt-discounts").append(...discounts);

  // Reuse the already-wired buttons and the amounts produced by the widget.
  const [secondary, book] = footer.children;
  secondary.classList.add("receipt-secondary");
  const summary = el(footer, "section", null, "card receipt-finance");
  footer.prepend(summary);
  const total = el(summary, "div", null, "receipt-total");
  const amount = el(total, "div");
  el(amount, "small", "Итого к оплате");
  el(amount, "strong", money(cost.total), "money");
  el(total, "span", share(cost.total).replace(copy[64] + guests + ")", " / чел"), "receipt-share");

  const progress = el(summary, "progress", null, "receipt-progress");
  progress.max = cost.total;
  progress.value = advance;
  progress.setAttribute("aria-label", "Доля предоплаты");

  const split = el(summary, "div", null, "receipt-split");
  const deposit = el(split, "div");
  el(deposit, "small", copy[14].trim());
  el(deposit, "strong", money(advance));
  const balance = el(split, "div");
  el(balance, "small", "Остаток на месте");
  el(balance, "strong", money(cost.total - advance));
  if (cost.birthday) el(summary, "small", copy[15].trim(), "receipt-note");
  summary.append(book);
  book.classList.add("receipt-book");
  const cancellation = el(footer, "p", copy[22], "receipt-cancellation");
  secondary.before(cancellation);
}
