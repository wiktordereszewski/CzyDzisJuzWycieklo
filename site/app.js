(() => {
  const TZ = "Europe/Warsaw";
  const NBSP = "\u00A0";

  const html = document.documentElement;
  const themeColorMeta = document.getElementById("theme-color-meta");
  const todayLabel = document.getElementById("today-label");
  const verdictEl = document.getElementById("verdict");
  const counterLineEl = document.getElementById("counter-line");
  const statsLineEl = document.getElementById("stats-line");
  const incidentBlockEl = document.getElementById("incident-block");
  const incidentTextEl = document.getElementById("incident-text");
  const incidentExtraEl = document.getElementById("incident-extra");
  const checkedLineEl = document.getElementById("checked-line");

  function getTodayWarsaw() {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: TZ,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date());
    const map = Object.fromEntries(parts.map((p) => [p.type, p.value]));
    return `${map.year}-${map.month}-${map.day}`;
  }

  function parseIsoDate(iso) {
    const [y, m, d] = iso.split("-").map(Number);
    return Date.UTC(y, m - 1, d);
  }

  function diffDays(laterIso, earlierIso) {
    return Math.round((parseIsoDate(laterIso) - parseIsoDate(earlierIso)) / 86400000);
  }

  function formatDatePl(iso) {
    const [y, m, d] = iso.split("-");
    return `${d}.${m}.${y}`;
  }

  function formatDateLongPl(iso) {
    const dt = new Date(parseIsoDate(iso));
    return new Intl.DateTimeFormat("pl-PL", {
      timeZone: "UTC",
      weekday: "long",
      day: "numeric",
      month: "long",
      year: "numeric",
    }).format(dt);
  }

  function formatTimestampPl(iso) {
    if (!iso) return null;
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return null;
    return new Intl.DateTimeFormat("pl-PL", {
      timeZone: TZ,
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    }).format(dt);
  }

  function pluralDays(n) {
    return n === 1 ? "dzień" : "dni";
  }

  function computeStats(data, todayIso) {
    const startIso = data.monitoringStarted || todayIso;
    const leaks = Array.isArray(data.leaks) ? data.leaks.filter((l) => l && l.date) : [];
    const sorted = [...leaks].sort((a, b) => {
      if (a.date !== b.date) return b.date.localeCompare(a.date);
      const scopeA = (a.scope || "pl").toLowerCase() === "pl" ? 1 : 0;
      const scopeB = (b.scope || "pl").toLowerCase() === "pl" ? 1 : 0;
      if (scopeA !== scopeB) return scopeB - scopeA;
      return (b.discoveredAt || "").localeCompare(a.discoveredAt || "");
    });

    const todayLeaks = sorted.filter((l) => l.date === todayIso);
    const leakedToday = todayLeaks.length > 0;
    const latestLeak = sorted[0] || null;

    const uniqueDates = [...new Set(sorted.map((l) => l.date))].sort();
    let daysSince = 0;
    let bestStreak = 0;

    if (uniqueDates.length === 0) {
      daysSince = Math.max(0, diffDays(todayIso, startIso));
      bestStreak = daysSince;
    } else {
      const lastDate = uniqueDates[uniqueDates.length - 1];
      daysSince = Math.max(0, diffDays(todayIso, lastDate));

      const firstDate = uniqueDates[0];
      if (diffDays(firstDate, startIso) > 0) {
        bestStreak = Math.max(bestStreak, diffDays(firstDate, startIso));
      }
      for (let i = 1; i < uniqueDates.length; i++) {
        const gap = Math.max(0, diffDays(uniqueDates[i], uniqueDates[i - 1]) - 1);
        bestStreak = Math.max(bestStreak, gap);
      }
      bestStreak = Math.max(bestStreak, daysSince);
    }

    return {
      todayIso,
      startIso,
      leakedToday,
      todayLeaks,
      latestLeak,
      hasAnyLeaks: sorted.length > 0,
      daysSince,
      bestStreak,
    };
  }

  function safeUrl(raw) {
    try {
      const u = new URL(raw);
      return u.protocol === "https:" || u.protocol === "http:" ? u.toString() : null;
    } catch {
      return null;
    }
  }

  function createExternalLink(url, text, title) {
    const a = document.createElement("a");
    a.href = url;
    a.target = "_blank";
    a.rel = "noopener noreferrer nofollow";
    a.textContent = text;
    if (title) a.title = title;
    return a;
  }

  function renderIncidentSentence(container, leak, prefixText) {
    container.replaceChildren();
    if (prefixText) {
      const strong = document.createElement("strong");
      strong.textContent = prefixText;
      container.appendChild(strong);
      container.appendChild(document.createTextNode(" "));
    }

    const summary = (leak.summary || "").trim();
    const ended = /[.!?]$/.test(summary) ? summary : `${summary}.`;
    container.appendChild(document.createTextNode(`${ended} `));

    const url = safeUrl(leak.sourceUrl);
    const label = leak.sourceName ? `wg${NBSP}${leak.sourceName}` : "źródło";
    if (url) {
      container.appendChild(createExternalLink(url, `(${label})`));
    } else {
      container.appendChild(document.createTextNode(`(${label})`));
    }
  }

  function renderExtraToday(container, items) {
    container.replaceChildren();
    container.appendChild(document.createTextNode(`Również dziś:${NBSP}`));
    items.forEach((item, idx) => {
      if (idx > 0) container.appendChild(document.createTextNode(", "));
      const name = (item.entity || "inny incydent").trim();
      const url = safeUrl(item.sourceUrl);
      const tooltip = item.sourceName ? `${name} (wg ${item.sourceName})` : name;
      if (url) {
        container.appendChild(createExternalLink(url, name, tooltip));
      } else {
        container.appendChild(document.createTextNode(name));
      }
      if (items.length === 1 && item.sourceName) {
        container.appendChild(document.createTextNode(` (wg${NBSP}${item.sourceName})`));
      }
    });
  }

  function render(leaksData, statusData) {
    const todayIso = getTodayWarsaw();
    const stats = computeStats(leaksData, todayIso);
    const state = stats.leakedToday ? "yes" : "no";

    html.dataset.state = state;
    themeColorMeta.content = stats.leakedToday ? "#b91c1c" : "#0e3b2c";

    const longDate = formatDateLongPl(todayIso);
    todayLabel.textContent = longDate.charAt(0).toUpperCase() + longDate.slice(1);

    verdictEl.textContent = stats.leakedToday ? "TAK" : "JESZCZE NIE";
    verdictEl.classList.toggle("verdict--yes", stats.leakedToday);
    verdictEl.classList.toggle("verdict--no", !stats.leakedToday);

    const dayWord = pluralDays(stats.daysSince);
    if (!stats.hasAnyLeaks) {
      counterLineEl.textContent = `${stats.daysSince}${NBSP}${dayWord} bez wycieku`;
      statsLineEl.textContent = `Monitorujemy od ${formatDatePl(stats.startIso)}. Na razie cisza.`;
    } else {
      counterLineEl.textContent =
        stats.daysSince === 0
          ? `0${NBSP}dni bez wycieku`
          : `${stats.daysSince}${NBSP}${dayWord} od ostatniego wycieku`;

      statsLineEl.textContent = `Rekord bez wycieku:${NBSP}${stats.bestStreak}${NBSP}${pluralDays(stats.bestStreak)}`;
    }

    if (stats.leakedToday) {
      const [primary, ...rest] = stats.todayLeaks;
      incidentBlockEl.hidden = false;
      renderIncidentSentence(
        incidentTextEl,
        primary,
        primary.entity ? `${primary.entity}:` : ""
      );

      if (rest.length > 0) {
        incidentExtraEl.hidden = false;
        renderExtraToday(incidentExtraEl, rest);
      } else {
        incidentExtraEl.hidden = true;
      }
    } else if (stats.latestLeak) {
      incidentBlockEl.hidden = false;
      incidentExtraEl.hidden = true;
      const last = stats.latestLeak;
      const who = last.entity ? `, ${last.entity}` : "";
      renderIncidentSentence(
        incidentTextEl,
        last,
        `Ostatnio (${formatDatePl(last.date)}${who}):`
      );
    } else {
      incidentBlockEl.hidden = true;
    }

    const formattedCheck = formatTimestampPl(statusData && statusData.lastChecked);
    checkedLineEl.textContent = formattedCheck
      ? `Ostatnio sprawdzono: ${formattedCheck}`
      : "Ostatnio sprawdzono: oczekuje na pierwszy skan";

    document.title = stats.leakedToday
      ? "Czy dziś już wyciekło? TAK (0 dni) | Wycieki danych w Polsce"
      : `Czy dziś już wyciekło? JESZCZE NIE (${stats.daysSince} ${dayWord}) | Wycieki danych`;
  }

  async function fetchJson(path, fallback) {
    try {
      const res = await fetch(`${path}?t=${Date.now()}`, { cache: "no-store" });
      if (!res.ok) return fallback;
      return await res.json();
    } catch {
      return fallback;
    }
  }

  async function init() {
    const [leaksData, statusData] = await Promise.all([
      fetchJson("data/leaks.json", { monitoringStarted: getTodayWarsaw(), leaks: [] }),
      fetchJson("data/status.json", {}),
    ]);
    render(leaksData, statusData);
  }

  init();
})();
