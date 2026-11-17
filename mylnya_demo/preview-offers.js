function layoutOffers(parent, cost) {
  const offers = [
    ["+1 час", "Час в подарок", ["При оплате 4 ч на основном тарифе"]],
    ["+2 часа", "Два часа в подарок", ["При оплате 8 ч на основном тарифе"]],
    [money(daytime) + "/ч", "Дневной тариф", ["Пн–Чт с 11:00 до 16:00", "до 6 гостей"]],
    ["−10%", "В честь дня рождения", cost.daily
      ? [copy[27]]
      : ["От " + birthdayMin + " часов", "Подтвердит администратор"]],
    ["−15%", "Гостям с инвалидностью", ["По документу", "Уточнит администратор"]],
  ];

  const rows = Array.from(parent.children);
  parent.className = "promo-offers";
  const automatic = el(parent, "section", null, "card promo-automatic");

  rows.forEach((row, index) => {
    const [benefit, title, conditions] = offers[index];
    const [description, action] = row.children;
    description.className = "promo-card-description";
    const heading = description.firstElementChild;
    heading.textContent = title;
    const subtitle = description.lastElementChild;
    subtitle.classList.add("promo-conditions");
    subtitle.replaceChildren();
    conditions.forEach(condition => el(subtitle, "span", condition));

    if (action) {
      row.className = "card promo-card";
      el(heading, "span", benefit, "promo-discount");
      const selected = action.classList.contains("on");
      action.classList.add("promo-card-action");
      action.setAttribute("aria-pressed", selected);
      if (selected) action.textContent = copy[60] + action.textContent;
    } else {
      row.className = "promo-row";
      el(row, "span", benefit, "promo-benefit");
      automatic.append(row);
    }
  });
  el(automatic, "small", "✦ Привилегии применяются к вашему расчёту автоматически", "promo-note");
  parent.prepend(automatic);
}
