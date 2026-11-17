const outlinePaths = {
  calendar: "M7 3v4m10-4v4M4 9h16M6 5h12a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2Z",
  clock: "M12 7v5l3 2m6-2a9 9 0 1 1-18 0 9 9 0 0 1 18 0Z",
  hourglass: "M6 3h12M6 21h12M8 3v4c0 2 4 4 4 5s-4 3-4 5v4m8-18v4c0 2-4 4-4 5s4 3 4 5v4",
  guests: "M2 20v-2a4 4 0 0 1 4-4h4a4 4 0 0 1 4 4v2m3-6a4 4 0 0 1 4 4v2M16 4a4 4 0 0 1 0 8M12 8a4 4 0 1 1-8 0 4 4 0 0 1 8 0Z",
  leaf: "M4 20 16 8m-9 9c-5-1-5-8 1-11 4-2 8-1 12-3-2 4-1 8-3 12-3 6-10 6-11 1",
  fire: "M12 22a7 7 0 0 0 7-7c0-4-3-7-5-9 0 3-1 4-2 5 0-4-2-7-4-9 1 5-4 7-4 13a8 8 0 0 0 8 7Z",
  towel: "M5 5h13a3 3 0 0 1 0 6H5a3 3 0 0 1 0-6Zm0 6h13a3 3 0 0 1 0 6H5a3 3 0 0 1 0-6Zm0-3h12m-12 6h12",
  gift: "M4 11h16v10H4zm-1-4h18v4H3zm9 0v14m0-14H8a2 2 0 1 1 2-3l2 3Zm0 0h4a2 2 0 1 0-2-3l-2 3Z",
};

function outlineIcon(name, size) {
  const ns = "http://www.w3.org/2000/svg";
  const icon = document.createElementNS(ns, "svg");
  const attributes = {
    width: size, height: size, viewBox: "0 0 24 24",
    fill: "none", stroke: "currentColor", "stroke-width": size === 14 ? 1.6 : 1.5,
    "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true",
  };
  Object.entries(attributes).forEach(([key, value]) => icon.setAttribute(key, value));
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", outlinePaths[name]);
  icon.append(path);
  return icon;
}

function shortVisitDate() {
  const months = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сент", "окт", "нояб", "дек"];
  const day = date(state[2]);
  return copy[40].split(" ")[day.getUTCDay()] + ", " + day.getUTCDate() + " " + months[day.getUTCMonth()];
}

function polishPreviewLayout() {
  if (tab === 0) {
    const fields = root.querySelectorAll("main .field");
    ["calendar", "clock", "hourglass", "guests"].forEach((name, i) => fields[i].prepend(outlineIcon(name, 16)));
    const dateCount = root.querySelector("main .count");
    dateCount.title = dateCount.textContent;
    dateCount.textContent = shortVisitDate();

    const estimate = root.querySelector(".estimate");
    const pricePanel = el(root, "section", null, "card visit-price");
    estimate.replaceWith(pricePanel);
    pricePanel.append(root.querySelector("main > small"), estimate);
  }

  if (tab === 1) {
    const chips = root.querySelectorAll(".chips button");
    ["leaf", "fire", "towel"].forEach((name, i) => {
      const chip = chips[i];
      chip.firstChild.nodeValue = copy[4 + i];
      chip.prepend(outlineIcon(name, 14));
    });
    const gift = root.querySelector(".prep .gift");
    gift.textContent = "✦ Травяной чай в подарок";
  }
}
