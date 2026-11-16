function layoutOffers(parent, cost) {
  const offers = [
    ["+1ч", "Час в подарок (4+1)", "При оплате 4 ч на основном тарифе"],
    ["+2ч", "Два часа в подарок (8+2)", "При оплате 8 ч на основном тарифе"],
    ["☀︎", "Дневной тариф • " + money(daytime).replaceAll(" ", "\u00a0") + "/ч", "До 6 гостей • Пн–Чт с 11:00 до 16:00"],
    ["−10%", "В честь дня рождения", cost.daily
      ? copy[27]
      : "От " + birthdayMin + " ч, без продления • подтвердит администратор"],
    ["−15%", "Гостям с инвалидностью", "Скидка по документу • уточнит администратор"],
  ];

  const rows = Array.from(parent.children);
  parent.className = "promo-offers";
  const automatic = el(parent, "section", null, "promo-group");
  el(automatic, "h2", "Срабатывают автоматически", "promo-group-heading");
  const personal = el(parent, "section", null, "promo-group promo-personal");
  el(personal, "h2", "Особые поводы (по выбору)", "promo-group-heading");

  rows.forEach((row, index) => {
    const [benefit, title, subtitle] = offers[index];
    const [description, action] = row.children;
    row.className = "card promo-card";
    description.className = "promo-card-description";
    description.firstElementChild.textContent = title;
    description.lastElementChild.textContent = subtitle;
    const orb = el(row, "span", benefit, "pebble-orb");
    if (index === 2) orb.setAttribute("aria-hidden", "true");
    row.prepend(orb);

    if (action) {
      const selected = action.classList.contains("on");
      action.classList.add("promo-card-action");
      action.setAttribute("aria-pressed", selected);
      if (selected) action.textContent = copy[60] + action.textContent;
      personal.append(row);
    } else {
      el(row, "span", "✦ Авто", "promo-card-auto");
      automatic.append(row);
    }
  });
}
