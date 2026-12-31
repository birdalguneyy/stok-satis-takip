(() => {
  "use strict";
  const root = document.getElementById("reporting-center");
  if (!root) return;
  const tabs = {
    overview: "Genel Bakış", ledger: "Tüm İşlemler", shifts: "Öğle & Gün Sonu",
    cash: "Kasa & Finans", products: "Ürün & Yumurta Analizi", staff: "Çalışan & Denetim",
    forecast: "AI & Tahminler",
  };
  const desktop = window.gallusDesktop?.isDesktop === true;
  if (desktop) {
    tabs.cleaning = "Temizlik Raporları";
    tabs.pcArchive = "PC Satış Arşivi";
  }
  const types = {
    "": "Tüm türler", sale: "Satış", collection: "Tahsilat", expense: "Gider",
    patron: "Patron nakit alımı", cash: "Kasa hareketi", report: "Öğle / gün sonu",
    cancel: "İptal", refund: "İade", audit: "Denetim",
  };
  const methods = {"": "Tüm yöntemler", nakit: "Nakit", kart: "POS", havale: "IBAN", veresiye: "Veresiye"};
  const names = {
    revenue: "Ciro", total_revenue: "Ciro", cogs: "Maliyet", total_cost: "Maliyet",
    gross_profit: "Brüt kâr", net_profit: "Net kâr", tx_count: "Satış adedi", sales_count: "Satış adedi",
    opening_cash: "Açılış kasası", expected_cash: "Beklenen kasa", counted_cash: "Beyan edilen kasa",
    cash_diff: "Kasa farkı", cash_sales: "Nakit satış", pos_sales: "POS satış", iban_sales: "IBAN satış",
    credit_sales: "Veresiye satış", credit_collections: "Tahsilatlar", credit_collections_cash: "Nakit tahsilat",
    credit_collections_pos: "POS tahsilat", credit_collections_iban: "IBAN tahsilat",
    cash_expenses: "Nakit gider", card_expenses: "Diğer gider", total_expenses: "Giderler",
    patron_withdrawals: "Patron nakit alımı", other_cash_in: "Diğer kasa girişleri", other_cash_out: "Diğer kasa çıkışları",
    cash_refunds: "Nakit iade", total_refunds: "İade tutarı", egg_koli: "Yumurta koli",
    egg_total_koli: "Yumurta koli", egg_total_pieces: "Yumurta adet", entered_pos: "Beyan edilen POS",
    expected_pos: "Beklenen POS", pos_diff: "POS farkı", cancelled_count: "İptal adedi",
    cancelled_amount: "İptal tutarı", edited_count: "Düzenleme adedi", unknown_cost_count: "Maliyeti eksik kalem",
  };
  const tr = new Intl.NumberFormat("tr-TR", {maximumFractionDigits: 2});
  const tl = new Intl.NumberFormat("tr-TR", {style: "currency", currency: "TRY"});
  const dateFmt = new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Istanbul"});
  const dayNow = () => dateFmt.format(new Date());
  const state = {tab: "overview", preset: desktop ? "today" : "last_30_days", page: 1, sort: "ts", direction: "desc", group: "", sequence: 0};
  const field = {};
  const cache = new Map();
  const num = (value) => value == null ? "—" : tr.format(value);
  const money = (value) => value == null ? "—" : tl.format(value);
  const fmt = (key, value) => /count|_koli|_pieces/.test(key) ? num(value) : money(value);
  const statusText = (value) => ({active: "Aktif", cancelled: "İptal", frozen: "Arşiv", legacy: "Geçmiş", closed: "Kapalı", open: "Açık"})[value] || value;
  const reportType = (value) => value === "midday" ? "Öğle" : "Gün sonu";

  function el(tag, value, className) {
    const node = document.createElement(tag);
    if (value != null) node.textContent = value;
    if (className) node.className = className;
    return node;
  }

  function button(label, action, className) {
    const node = el("button", label, className);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }

  function panel(title, ...nodes) {
    const node = el("section", null, "report-panel");
    node.append(el("h3", title), ...nodes);
    return node;
  }

  function select(options, value) {
    const node = el("select");
    for (const [key, label] of Object.entries(options)) node.add(new Option(label, key));
    node.value = value;
    return node;
  }

  function params(overrides) {
    const values = {preset: state.preset};
    for (const [key, input] of Object.entries(field)) if (input.value) values[key] = input.value;
    return new URLSearchParams({...values, ...overrides});
  }

  async function request(path, extra, post = false) {
    const query = params(extra);
    const url = `/api/reporting/${path}?${query}`;
    const cached = cache.get(url);
    if (!post && cached && Date.now() - cached.time < 12000) return cached.data;
    const response = await fetchWithAuth(url, {method: post ? "POST" : "GET", cache: "no-store"});
    const data = await response.json();
    if (!response.ok || data.ok === false) throw new Error(data.message || "Rapor yüklenemedi.");
    if (!post) {
      if (cache.size >= 24) cache.delete(cache.keys().next().value);
      cache.set(url, {time: Date.now(), data});
    }
    return data;
  }

  function table(columns, rows, {sort, rowAction, group, allSelect} = {}) {
    const box = el("div", null, "report-table");
    const grid = el("table");
    const head = grid.createTHead().insertRow();
    for (const [label, , key] of columns) {
      const th = el("th");
      th.scope = "col";
      if (key === "select" && allSelect) th.append(allSelect);
      else if (sort && key) {
        th.append(button(label + (state.sort === key ? (state.direction === "desc" ? " ↓" : " ↑") : ""), () => sort(key)));
        if (state.sort === key) th.setAttribute("aria-sort", state.direction === "desc" ? "descending" : "ascending");
      } else th.textContent = label;
      head.append(th);
    }
    const tbody = grid.createTBody();
    if (!rows.length) {
      const empty = tbody.insertRow().insertCell();
      empty.colSpan = columns.length;
      empty.textContent = "Bu filtrelerle kayıt bulunamadı.";
    }
    let currentGroup;
    for (const row of rows) {
      if (group && group(row) !== currentGroup) {
        currentGroup = group(row);
        const header = tbody.insertRow();
        header.className = "report-group";
        const cell = header.insertCell();
        cell.colSpan = columns.length;
        cell.textContent = currentGroup || "Belirtilmemiş";
      }
      const trNode = tbody.insertRow();
      for (const [, get] of columns) {
        const value = get(row);
        const cell = trNode.insertCell();
        if (value instanceof Node) cell.append(value);
        else cell.textContent = value ?? "—";
      }
      if (rowAction) trNode.addEventListener("click", (event) => {
        if (!event.target.closest("button, input, a")) rowAction(row);
      });
    }
    box.append(grid);
    return box;
  }

  function defs(entries) {
    const dl = el("dl", null, "report-definition");
    for (const [key, value] of entries) dl.append(el("dt", key), el("dd", value ?? "—"));
    return dl;
  }

  const header = el("div", null, "report-toolbar");
  const exports = el("div", null, "report-actions");
  const nav = el("nav", null, "report-nav");
  const filters = el("details", null, "report-filters");
  const form = el("form");
  const filterGrid = el("div", null, "report-filter-grid");
  const body = el("div", null, "report-body");
  const dialog = el("dialog");
  const detailBody = el("div", null, "report-detail");
  body.setAttribute("aria-live", "polite");
  dialog.setAttribute("aria-label", "İşlem detayları");
  dialog.append(button("Paneli kapat", () => dialog.close()), detailBody);
  header.append(el("h2", "Hesap Kitap"), exports);
  for (const [key, label] of Object.entries(tabs)) nav.append(button(label, () => open(key)));
  const preset = select({today: "Bugün", yesterday: "Dün", this_week: "Bu hafta", last_week: "Geçen hafta",
    this_month: "Bu ay", last_month: "Geçen ay", last_30_days: "Son 30 gün", all: "Tüm zamanlar", custom: "Özel aralık"}, state.preset);
  function addField(key, label, type, options) {
    const wrap = el("label", label);
    const input = options ? select(options, "") : el("input");
    if (!options) input.type = type;
    wrap.append(input);
    filterGrid.append(wrap);
    field[key] = input;
  }
  const presetLabel = el("label", "Dönem");
  presetLabel.append(preset);
  filterGrid.append(presetLabel);
  addField("start", "Başlangıç", "date");
  addField("end", "Bitiş", "date");
  addField("start_time", "İlk saat", "time");
  addField("end_time", "Son saat", "time");
  addField("staff", "Çalışan", "search");
  addField("product", "Ürün", "search");
  addField("category", "Kategori", "search");
  addField("customer", "Müşteri", "search");
  addField("payment_method", "Ödeme yöntemi", null, methods);
  addField("tx_type", "İşlem türü", null, types);
  addField("shift_part", "Vardiya", null, {"": "Tam gün", morning: "Öğle öncesi", afternoon: "Öğle sonrası"});
  addField("receipt_no", "İşlem numarası", "search");
  addField("channel", "Kanal", null, {"": "Tümü", magaza: "Mağaza", internet: "İnternet"});
  addField("note", "Not", "search");
  addField("min_amount", "En düşük tutar", "number");
  addField("max_amount", "En yüksek tutar", "number");
  field.start.addEventListener("change", () => { preset.value = "custom"; });
  field.end.addEventListener("change", () => { preset.value = "custom"; });
  preset.addEventListener("change", () => {
    if (preset.value === "custom") return;
    field.start.value = field.end.value = "";
    form.requestSubmit();
  });
  const submit = button("Filtrele", () => {}, "report-primary");
  submit.type = "submit";
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    state.preset = preset.value;
    state.page = 1;
    weekday = "";
    _selectedSaleIds.clear();
    load();
  });
  form.append(filterGrid, submit, button("Temizle", () => { form.reset(); form.requestSubmit(); }));
  filters.open = matchMedia("(min-width: 760px)").matches;
  filters.append(el("summary", "Ortak filtreler"), form);
  root.append(header, nav, filters, body, dialog);

  function drill(values, tab = "ledger") {
    for (const [key, value] of Object.entries(values)) {
      if (key === "preset") state.preset = preset.value = value;
      else if (field[key]) field[key].value = value;
    }
    open(tab);
  }

  async function exportReport(format) {
    const kind = {overview: "overview", ledger: "sales", shifts: "shift", cash: "cash", products: "product",
      staff: "staff"}[state.tab];
    if (!kind) return;
    try {
      const response = await fetchWithAuth(`/api/reporting/export/${kind}/${format}?${params()}`);
      if (!response.ok) throw new Error("Rapor dışa aktarılamadı.");
      if (format === "print") {
        const preview = el("iframe", null, "report-print-preview");
        preview.title = "A4 rapor önizlemesi";
        preview.setAttribute("sandbox", "allow-same-origin allow-modals");
        preview.srcdoc = await response.text();
        const print = button("PDF kaydet / A4 yazdır", () => preview.contentWindow.print(), "report-primary");
        if (!dialog.open) dialog.showModal();
        detailBody.replaceChildren(print, preview);
        return;
      }
      const url = URL.createObjectURL(await response.blob());
      const link = el("a");
      link.href = url;
      link.download = `gallus-rapor.${format}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 10000);
    } catch (error) {
      showToast(error.message);
    }
  }

  function bars(title, rows, label, key, formatter, click) {
    const list = el("div", null, "report-bars");
    const max = rows.reduce((m, row) => Math.max(m, Math.abs(row[key] || 0)), 1);
    for (const row of rows) {
      const bar = button("", () => click(row), "report-bar");
      const fill = el("i");
      fill.style.width = `${100 * Math.abs(row[key] || 0) / max}%`;
      bar.append(el("span", row[label]), fill, el("span", formatter(row[key])));
      list.append(bar);
    }
    if (!rows.length) list.append(el("p", "Kayıt bulunamadı.", "report-muted"));
    return panel(title, list);
  }

  function hours(row) {
    const h = String(row.hour).padStart(2, "0");
    drill({start_time: h + ":00", end_time: h + ":59"});
  }

  function days(row) {
    drill({preset: "custom", start: row.date, end: row.end || row.date});
  }

  function periodRows(rows, period) {
    const buckets = new Map();
    for (const row of rows) {
      const date = new Date(row.date + "T00:00:00Z");
      if (period === "month") date.setUTCDate(1);
      if (period === "week") date.setUTCDate(date.getUTCDate() - ((date.getUTCDay() + 6) % 7));
      const key = date.toISOString().slice(0, 10);
      if (period === "week") date.setUTCDate(date.getUTCDate() + 6);
      if (period === "month") date.setUTCMonth(date.getUTCMonth() + 1, 0);
      const entry = buckets.get(key) || {date: key, end: date.toISOString().slice(0, 10), revenue: 0};
      entry.revenue += row.revenue;
      buckets.set(key, entry);
    }
    return [...buckets.values()];
  }

  async function buildHesapKitapWorkspace() {
    const todayStr = dayNow();
    const fetchJsonSafe = async (url) => {
      try {
        const r = await fetchWithAuth(url, { cache: "no-store" });
        if (!r.ok) return null;
        return await r.json();
      } catch (_) { return null; }
    };
    const [salesData, cashSum, vaultData] = await Promise.all([
      request("ledger", { preset: field.start?.value ? "custom" : "today", tx_type: "sale", page: 1, page_size: 150, sort: "ts", direction: "desc" }).catch(() => ({ rows: [] })),
      fetchJsonSafe(`/api/cash-day/summary?business_date=${encodeURIComponent(todayStr)}`),
      fetchJsonSafe(`/api/cash-day/lower-drawer`),
    ]);

    const wrap = el("div", null, "hk-workspace");
    // --- LEFT: Expandable Single-Line Daily Sales + Bottom Totals Bar ---
    const leftCard = el("section", null, "report-panel hk-sales-card");
    const leftHead = el("div", null, "hk-card-head");
    leftHead.append(el("h3", "🧾 Günlük Satışlar (Tek Satır · Detay için tıklayın)"));
    leftCard.append(leftHead);

    const salesRows = (salesData.rows || []).filter((r) => !r.is_cancelled && r.status !== "cancelled");
    const listWrap = el("div", null, "hk-sales-list");

    let posTotal = 0, cashTotal = 0, creditTotal = 0, ibanTotal = 0, grandTotal = 0;
    const payLabel = (m) => ({ nakit: "💵 Nakit", kart: "💳 POS", veresiye: "📒 Veresiye", havale: "🏦 IBAN" })[String(m || "").toLowerCase()] || (m || "—");

    if (!salesRows.length) {
      listWrap.append(el("p", "Bugün henüz kayıtlı satış yok.", "report-muted hk-empty"));
    } else {
      for (const row of salesRows) {
        const amt = Number(row.amount || row.total_amount || 0);
        const pm = String(row.payment_method || "").toLowerCase();
        grandTotal += amt;
        if (pm === "kart") posTotal += amt;
        else if (pm === "nakit") cashTotal += amt;
        else if (pm === "veresiye") creditTotal += amt;
        else if (pm === "havale") ibanTotal += amt;

        const itemBox = el("div", null, "hk-sale-row-wrap");
        const line = button("", async () => {
          const isOpen = itemBox.classList.toggle("open");
          chev.textContent = isOpen ? "▴" : "▾";
          if (!isOpen || detailSlot.dataset.loaded === "1") return;
          detailSlot.textContent = "Detay yükleniyor...";
          try {
            const detRes = await fetchWithAuth(`/api/reporting/detail/sale/${encodeURIComponent(row.entity_id || row.id)}`, { cache: "no-store" });
            const det = await detRes.json();
            detailSlot.dataset.loaded = "1";
            detailSlot.replaceChildren();
            const dObj = det.sale || det.detail || det;
            const items = det.items || dObj.items || [];
            if (items.length) {
              const ul = el("ul", null, "hk-detail-items");
              for (const it of items) {
                ul.append(el("li", `${it.product_name || it.name || "Ürün"} — ${num(it.quantity)} ${it.unit || "adet"} × ${money(it.unit_price)} = ${money(it.subtotal)}`));
              }
              detailSlot.append(ul);
            }
            const meta = el("div", null, "hk-detail-meta");
            const metaParts = [];
            const custTxt = dObj.customer_name || row.customer || row.customer_name;
            const staffTxt = dObj.created_by || row.staff || dObj.actor || row.actor;
            const noteTxt = dObj.note || row.note;
            if (custTxt) metaParts.push(`Müşteri: ${custTxt}`);
            if (staffTxt) metaParts.push(`Kasiyer: ${staffTxt}`);
            if (noteTxt) metaParts.push(`Not: ${noteTxt}`);
            meta.textContent = metaParts.join(" · ") || "Fiş detayı görüntülendi.";
            const printBtn = button("🖨️ Yazdır", (ev) => {
              ev.stopPropagation();
              if (typeof window.printReceiptSmart === "function") {
                window.printReceiptSmart({
                  id: row.entity_id || row.id,
                  receipt_no: row.receipt_no || dObj.receipt_no,
                  sold_at: row.ts || dObj.sold_at,
                  payment_method: row.payment_method,
                  customer_name: custTxt,
                  note: noteTxt,
                  total_amount: amt,
                  items,
                }, { force: true });
              }
            }, "hk-mini-btn");
            detailSlot.append(meta, printBtn);
            if (desktop) {
              const videoBtn = button("📹 Satış Anı Kaydını İzle", (ev) => {
                ev.stopPropagation();
                if (typeof window.openGallusSaleCameraVideo === "function") {
                  window.openGallusSaleCameraVideo({
                    saleId: row.entity_id || row.id,
                    receiptNo: row.receipt_no || dObj.receipt_no,
                    soldAt: row.ts || dObj.sold_at,
                    label: row.receipt_no ? `#${row.receipt_no}` : `#${row.entity_id || row.id}`,
                  });
                }
              }, "hk-mini-btn");
              detailSlot.append(videoBtn);
            }
          } catch (_) {
            detailSlot.textContent = "Detay yüklenemedi.";
          }
        }, "hk-sale-line");

        const hhmm = String(row.ts || "").replace("T", " ").slice(11, 16) || "—";
        const rcpt = row.receipt_no ? `#${row.receipt_no}` : `#${row.entity_id || row.id || "-"}`;
        const summary = String(row.product_summary || row.summary || row.title || "Satış");
        const chev = el("span", "▾", "hk-chev");
        const nodes = [
          el("span", hhmm, "hk-col-time"),
          el("span", rcpt, "hk-col-rcpt"),
          el("span", payLabel(pm), "hk-col-pay"),
          el("span", summary, "hk-col-sum"),
          el("strong", money(amt), "hk-col-amt"),
        ];
        if (desktop) {
          const vMini = button("📹", (ev) => {
            ev.stopPropagation();
            if (typeof window.openGallusSaleCameraVideo === "function") {
              window.openGallusSaleCameraVideo({
                saleId: row.entity_id || row.id,
                receiptNo: row.receipt_no,
                soldAt: row.ts,
                label: rcpt,
              });
            }
          }, "hk-mini-btn");
          vMini.title = "Bu satışın kamera kaydını izle";
          nodes.push(vMini);
        } else {
          nodes.push(el("span", ""));
        }
        nodes.push(chev);
        line.append(...nodes);
        const detailSlot = el("div", null, "hk-sale-detail");
        itemBox.append(line, detailSlot);
        listWrap.append(itemBox);
      }
    }
    leftCard.append(listWrap);

    // Bottom totals bar: POS, Nakit, (Veresiye/IBAN if >0), Toplam
    const totalsBar = el("div", null, "hk-totals-bar");
    const addTot = (label, val, cls = "") => {
      const box = el("div", null, `hk-tot-box ${cls}`);
      box.append(el("small", label), el("strong", money(val)));
      totalsBar.append(box);
    };
    addTot("💳 POS", posTotal, "hk-tot-pos");
    addTot("💵 Nakit", cashTotal, "hk-tot-cash");
    if (creditTotal > 0.005) addTot("📒 Veresiye", creditTotal);
    if (ibanTotal > 0.005) addTot("🏦 IBAN", ibanTotal);
    addTot("🧾 Toplam Satış", grandTotal, "hk-tot-grand");
    leftCard.append(totalsBar);

    // --- RIGHT: Öğle Sonu, Gün Sonu, Alt Çekmece & Kasa Kontrolü ---
    const rightCol = el("div", null, "hk-right-col");

    const cs = cashSum || {};
    const midday = cs.midday || {};
    const dayObj = cs.day || {};
    const vaultBal = Number(vaultData?.balance ?? cs.lower_drawer_vault_balance ?? cs.total_lower_drawer_cash ?? 0);
    const todayLowerIn = Number(cs.total_lower_drawer_cash ?? vaultData?.today_transferred ?? 0);
    const todayLowerOut = Number(cs.lower_drawer_patron_withdrawals ?? vaultData?.today_patron_withdrawals ?? 0);
    const upperCash = Number(cs.expected_cash ?? vaultData?.upper_drawer_cash ?? 0);

    // Öğle Sonu card
    const middayCard = el("section", null, "report-panel hk-side-card");
    const mdDone = String(midday.status || dayObj.midday_status || "").toLowerCase() === "completed";
    middayCard.append(
      el("h3", "☀️ Öğle Sonu Raporu"),
      defs([
        ["Durum", mdDone ? "✅ Tamamlandı" : "⏳ Bekliyor"],
        ["Alt Çekmece", money(Number(dayObj.midday_lower_drawer_cash || 0))],
        ["Üst Çekmece", money(Number(dayObj.midday_upper_drawer_cash || 0))],
        ["Fark", dayObj.midday_cash_diff != null ? money(Number(dayObj.midday_cash_diff)) : "—"],
      ]),
      button(mdDone ? "Öğle Raporunu Gör" : "☀️ Öğle Sonu Al", () => {
        if (typeof window.openMiddayCloseModal === "function") window.openMiddayCloseModal();
        else drill({}, "shifts");
      }, "report-primary hk-full-btn")
    );

    // Gün Sonu card
    const dayEndCard = el("section", null, "report-panel hk-side-card");
    const dayClosed = Boolean(cs.is_closed);
    dayEndCard.append(
      el("h3", "🌙 Gün Sonu Raporu"),
      defs([
        ["Durum", dayClosed ? "🔒 Kapalı" : (cs.is_open ? "🟢 Açık" : "⚪ Açılmadı")],
        ["Beklenen Kasa", money(upperCash)],
        ["Beyan / Sayılan", dayObj.counted_cash != null ? money(Number(dayObj.counted_cash)) : "—"],
        ["Fark", dayObj.cash_diff != null ? money(Number(dayObj.cash_diff)) : "—"],
      ]),
      button(dayClosed ? "Gün Sonu Raporları" : "📊 Gün Sonu Al", () => {
        if (!dayClosed && typeof window.openDayCloseModal === "function") window.openDayCloseModal(false);
        else drill({}, "shifts");
      }, "hk-full-btn")
    );

    // Alt Çekmece & Kasa Kontrolü card (persistent balance memory!)
    const vaultCard = el("section", null, "report-panel hk-side-card hk-vault-card");
    const vaultHero = el("div", null, "hk-vault-hero");
    vaultHero.append(el("small", "ALT ÇEKMECE HAFIZASI (BÜTÜN PARA)"), el("strong", money(vaultBal)));
    const vaultActions = el("div", null, "hk-vault-actions");
    vaultActions.append(
      button("⬇️ Bütün Parayı Alt Çekmeceye Al", () => {
        if (typeof window.openDrawerLimitTransferModal === "function") window.openDrawerLimitTransferModal();
        else if (typeof window.openMiddayCloseModal === "function") window.openMiddayCloseModal();
      }, "hk-btn-green hk-full-btn"),
      button("💸 Alt Çekmeceden Para Aldı", () => {
        if (typeof window.openPatronQuickWithdrawModal === "function") window.openPatronQuickWithdrawModal("lower");
      }, "hk-btn-purple hk-full-btn"),
      button("💵 Üst Çekmeceden Para Aldı", () => {
        if (typeof window.openPatronQuickWithdrawModal === "function") window.openPatronQuickWithdrawModal("upper");
      }, "hk-full-btn")
    );
    vaultCard.append(
      el("h3", "⬇️ Alt Çekmece & Kasa Kontrolü"),
      vaultHero,
      defs([
        ["Üst Çekmece (Kasa)", money(upperCash)],
        ["Bugün Alınan (Bütün)", money(todayLowerIn)],
        ["Patron Alt Çekmeceden", money(todayLowerOut)],
      ]),
      vaultActions
    );

    rightCol.append(vaultCard, middayCard, dayEndCard);
    wrap.append(leftCard, rightCol);
    return wrap;
  }

  async function overview() {
    const [data, charts, hkWorkspace] = await Promise.all([request("overview"), request("charts"), buildHesapKitapWorkspace()]);
    const kpis = el("div", null, "report-kpis");
    const destinations = {
      cash_sales: {payment_method: "nakit", tx_type: "sale"}, pos_sales: {payment_method: "kart", tx_type: "sale"},
      iban_sales: {payment_method: "havale", tx_type: "sale"}, credit_sales: {payment_method: "veresiye", tx_type: "sale"},
      credit_collections: {tx_type: "collection"}, total_expenses: {tx_type: "expense"},
      patron_withdrawals: {tx_type: "patron"}, cancelled_amount: {tx_type: "cancel"}, total_refunds: {tx_type: "refund"},
    };
    for (const card of data.cards) {
      const tile = button("", () => {
        if (card.key === "egg_koli") drill({}, "products");
        else if (["expected_cash", "cash_diff"].includes(card.key)) drill({}, "cash");
        else drill({tx_type: "sale", payment_method: "", ...destinations[card.key]});
      }, "report-kpi");
      const comparisons = [[card.vs_prev, "Önceki dönem"], [card.vs_week, "Geçen hafta"], [card.vs_month, "Geçen ay"]]
        .filter(([delta]) => delta?.abs != null)
        .map(([delta, label]) => `${label} ${delta.pct == null ? "" : (delta.pct > 0 ? "+" : "") + num(delta.pct) + "%"}`);
      const value = card.unit === "₺" ? money(card.value) : num(card.value) + (card.unit ? " " + card.unit : "");
      tile.append(el("small", card.title), el("strong", value));
      if (card.subtitle) tile.append(el("small", card.subtitle));
      if (comparisons.length) tile.append(el("small", comparisons.join(" · ")));
      kpis.append(tile);
    }
    const grid = el("div", null, "report-grid");
    const chartPeriod = select({hour: "Saatlik", day: "Günlük", week: "Haftalık", month: "Aylık"}, "day");
    chartPeriod.setAttribute("aria-label", "Grafik dönemi");
    const chartHost = el("div");
    const renderRevenue = () => chartHost.replaceChildren(
      chartPeriod.value === "hour"
        ? bars("Saatlik ciro", charts.hourly, "hour", "revenue", money, hours)
        : bars("Ciro", periodRows(charts.daily, chartPeriod.value), "date", "revenue", money, days)
    );
    chartPeriod.addEventListener("change", renderRevenue);
    renderRevenue();
    grid.append(panel("Ciro grafiği", chartPeriod, chartHost),
      bars("Satış adedi", charts.daily, "date", "count", num, days),
      bars("Kâr trendi", charts.daily, "date", "profit", money, days),
      bars("Saatlik yumurta", charts.hourly, "hour", "egg_pieces", num, hours),
      bars("Ödeme dağılımı", Object.entries(charts.payment_mix).map(([key, value]) => ({key, name: names[key] || key, value})), "name", "value", money,
        row => drill({payment_method: ({cash: "nakit", pos: "kart", iban: "havale", credit: "veresiye"})[row.key] || row.key})),
      bars("Öğle ve akşam cirosu", Object.entries(charts.midday_vs_evening).map(([key, value]) => ({
        key, name: key === "morning" ? "Öğle öncesi" : "Öğle sonrası", value,
      })), "name", "value", money, row => drill({shift_part: row.key})),
      bars("En çok satan ürünler", charts.top_products, "name", "qty", num, row => drill({product: row.name})),
      bars("En çok kazandıran ürünler", charts.top_profit_products, "name", "profit", money, row => drill({product: row.name})),
      bars("Kategori cirosu", charts.categories, "name", "revenue", money, row => drill({category: row.name})),
      bars("Çalışan cirosu", charts.staff, "name", "revenue", money, row => drill({staff: row.name})),
    );
    const heat = el("div", null, "report-heat");
    const peak = Math.max(1, ...charts.heatmap.flat());
    heat.append(el("span", "Saat"));
    for (let h = 0; h < 24; h++) heat.append(el("span", String(h)));
    ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"].forEach((name, d) => {
      heat.append(el("span", name));
      for (let h = 0; h < 24; h++) {
        const total = charts.heatmap[d][h];
        const tile = button("", () => {
          const hour = String(h).padStart(2, "0");
          weekday = String(d);
          drill({start_time: hour + ":00", end_time: hour + ":59"});
        });
        tile.style.opacity = .12 + .88 * total / peak;
        tile.title = `${name} ${h}:00 · ${total} satış`;
        tile.setAttribute("aria-label", tile.title);
        heat.append(tile);
      }
    });
    grid.append(panel("Gün / saat satış yoğunluğu", heat));
    const alerts = el("div", null, "report-actions");
    for (const alert of data.alerts) alerts.append(button(alert.title, () => {
      if (alert.entity_id && ["sale", "shift_report"].includes(alert.entity)) return detail(alert.entity, alert.entity_id);
      const target = {shift: "shifts", product: "products", cash: "cash", audit: "staff"}[alert.entity] || "ledger";
      drill(alert.date ? {preset: "custom", start: alert.date, end: alert.date} : {}, target);
    }, "report-alert"));
    return [hkWorkspace, kpis, ...(data.alerts.length ? [panel("Uyarılar", alerts)] : []), grid];
  }

  function optionsRow(...nodes) {
    const wrap = el("div", null, "report-actions");
    wrap.append(...nodes);
    return wrap;
  }

  let weekday = "";
  async function ledger() {
    const [data, charts] = await Promise.all([
      request("ledger", {page: state.page, sort: state.sort, direction: state.direction, weekday}),
      request("charts", {weekday}),
    ]);
    const activeRows = data.rows.filter(row => row.entity === "sale" && row.status !== "cancelled");
    const selected = el("span");
    const cancel = button("Seçilenleri iptal et", () => {
      if (_selectedSaleIds.size) promptCancelRecord("bulk_sale", null, `${_selectedSaleIds.size} satış`, null);
    });
    const group = select({"": "Gruplandırma yok", date: "Tarihe göre", staff: "Çalışana göre",
      payment_method: "Ödeme yöntemine göre", type_label: "İşlem türüne göre"}, state.group);
    group.setAttribute("aria-label", "İşlemleri gruplandır");
    group.addEventListener("change", () => { state.group = group.value; load(); });
    const refreshSelection = () => {
      selected.textContent = `${_selectedSaleIds.size} seçili`;
      cancel.disabled = !_selectedSaleIds.size;
    };
    refreshSelection();
    const checkboxes = [];
    const all = el("input");
    all.type = "checkbox";
    all.setAttribute("aria-label", "Bu sayfadaki satışları seç");
    all.checked = activeRows.length > 0 && activeRows.every(row => _selectedSaleIds.has(String(row.entity_id)));
    all.disabled = !activeRows.length;
    all.addEventListener("change", () => {
      for (const [id, input] of checkboxes) {
        input.checked = all.checked;
        if (all.checked) _selectedSaleIds.add(id);
        else _selectedSaleIds.delete(id);
      }
      refreshSelection();
    });
    const rowAction = row => detail(row.entity, row.entity_id);
    const displayRows = state.group ? [...data.rows].sort((a, b) =>
      String(a[state.group] || "").localeCompare(String(b[state.group] || ""), "tr")) : data.rows;
    const listing = table([
      ["Seç", row => {
        if (row.entity !== "sale" || row.status === "cancelled") return "";
        const id = String(row.entity_id);
        const input = el("input");
        input.type = "checkbox";
        input.checked = _selectedSaleIds.has(id);
        input.setAttribute("aria-label", `${row.receipt_no} seç`);
        input.addEventListener("change", () => {
          if (input.checked) _selectedSaleIds.add(id);
          else _selectedSaleIds.delete(id);
          all.checked = checkboxes.every(([, cb]) => cb.checked);
          refreshSelection();
        });
        checkboxes.push([id, input]);
        return input;
      }, "select"],
      ["İşlem no", row => button(row.receipt_no || row.id, () => rowAction(row), "report-link"), "receipt_no"],
      ["Tarih / saat", row => row.ts, "ts"], ["Tür", row => row.type_label, "type_label"],
      ["Çalışan", row => row.staff, "staff"], ["Müşteri", row => row.customer, "customer"],
      ["Ürün / açıklama", row => row.product_summary, "product_summary"],
      ["Ödeme", row => methods[row.payment_method] || row.payment_method, "payment_method"],
      ["Tutar", row => money(row.amount), "amount"], ["Kasa etkisi", row => money(row.cash_effect), "cash_effect"],
      ["Durum", row => statusText(row.status), "status"],
    ], displayRows, {rowAction, allSelect: all, group: state.group ? row => row[state.group] : null, sort: key => {
      state.direction = state.sort === key && state.direction === "desc" ? "asc" : "desc";
      state.sort = key;
      state.page = 1;
      load();
    }});
    const previous = button("Önceki", () => { state.page--; load(); });
    const next = button("Sonraki", () => { state.page++; load(); });
    previous.disabled = data.page <= 1;
    next.disabled = data.page * data.page_size >= data.total;
    const chartGrid = el("div", null, "report-grid");
    chartGrid.append(
      bars("Günlük ciro", charts.daily, "date", "revenue", money, days),
      bars("Günlük yumurta koli", charts.daily, "date", "egg_koli", num, days),
      bars("Günlük gider", charts.daily, "date", "expense", money, days),
    );
    return [defs([
      ["Seçili dönem cirosu", money(data.metrics.revenue)],
      ["Yumurta", eggSummary(data.metrics.egg)],
      ["Gider", money(data.metrics.total_expenses)],
    ]), chartGrid,optionsRow(group, selected, cancel, button("İnternet satışı gir", () => openOnlineSaleModal()), ...(weekday ? [button("Gün filtresini kaldır", () => { weekday = ""; load(); })] : [])),
      listing, optionsRow(previous, el("span", `${data.page} / ${Math.max(1, Math.ceil(data.total / data.page_size))} · ${data.total} işlem`), next)];
  }
  async function shifts() {
    const data = await request("shifts");
    const day = el("input");
    day.type = "date";
    day.value = data.period.end || dayNow();
    day.setAttribute("aria-label", "Karşılaştırma tarihi");
    const compare = el("div");
    async function comparison(middayId = "") {
      compare.replaceChildren(el("p", "Karşılaştırma yükleniyor…"));
      try {
        const result = await request("compare", {date: day.value, midday_id: middayId});
        const shift = select(Object.fromEntries(result.midday_reports.map(row => [row.id, row.report_no])), result.selected_midday_id);
        shift.setAttribute("aria-label", "Karşılaştırılacak öğle raporu");
        shift.addEventListener("change", () => comparison(shift.value));
        const grid = table([
          ["Kalem", row => names[row.key] || row.key], ["Sabah–öğle", row => fmt(row.key, row.morning)],
          ["Öğle–akşam", row => fmt(row.key, row.afternoon)], ["Tam gün", row => fmt(row.key, row.full)],
        ], result.table);
        compare.replaceChildren(optionsRow(el("span", `${result.has_measured_cutoff ? "Öğle ayrımı" : "Saat eşiği (öğle kaydı yok)"} ${result.cutoff.slice(11, 16)}`, "report-muted"),
          ...(result.midday_reports.length ? [shift] : [])), grid);
      } catch (error) { compare.replaceChildren(el("p", error.message)); }
    }
    day.addEventListener("change", () => comparison());
    comparison();
    const listing = table([
      ["Rapor no", row => button(row.report_no, () => detail("shift_report", row.id), "report-link")],
      ["Tür", row => reportType(row.report_type)], ["Alınma zamanı", row => row.created_at], ["Çalışan", row => row.created_by],
      ["Kapsam", row => `${row.period_start.slice(11)}–${row.period_end.slice(11)}`],
      ["Ciro", row => money(row.total_revenue)], ["Açılış", row => money(row.opening_cash)],
      ["Beklenen", row => money(row.expected_cash)], ["Beyan", row => money(row.counted_cash)], ["Fark", row => money(row.cash_diff)],
    ], data.reports, {rowAction: row => detail("shift_report", row.id)});
    const legacy = data.live_only.map(row => button(`${row.business_date} · ${reportType(row.type)} · Geçmiş kasa kaydı`,
      () => {
        detailSequence++;
        if (!dialog.open) dialog.showModal();
        detailBody.replaceChildren(panel("Geçmiş kasa kaydı", defs([
          ["Tür", reportType(row.type)], ["Alınma zamanı", row.closed_at], ["Çalışan", row.closed_by],
          ["Beklenen kasa", money(row.expected_cash)], ["Beyan edilen kasa", money(row.counted_cash)],
          ["Kasa farkı", money(row.cash_diff)], ["Çalışan notu", row.closing_note],
          ["Arşiv", "İşlem ayrıntıları bu kapanışta kaydedilmemiş."],
        ])));
      }));
    return [panel("Rapor arşivi", listing, optionsRow(...legacy)), panel("Vardiya karşılaştırması", day, compare)];
  }

  async function cash() {
    const data = await request("cash");
    const timeline = table([
      ["Tarih / saat", row => row.ts], ["Açıklama", row => row.key.startsWith("movement-")
        ? button(row.label, () => detail("cash_movement", row.key.slice(9)), "report-link") : row.label],
      ["Hareket", row => row.opening ? money(row.amount) : money((row.sign === "-" ? -1 : 1) * row.amount)],
      ["Kasa etkisi", row => row.opening ? "—" : money(row.cash_effect)],
      ["İşlem sonrası bakiye", row => money(row.balance)],
    ], data.timeline);
    const daysList = table([
      ["Tarih", row => row.business_date], ["Açılış", row => money(row.opening_amount)],
      ["Kapanış beyanı", row => money(row.counted_cash)], ["Beklenen", row => money(row.expected_cash)],
      ["Kasa farkı", row => money(row.cash_diff)], ["Durum", row => statusText(row.status)],
    ], data.cash_days);
    const grid = el("div", null, "report-grid");
    grid.append(bars("Kasa bakiyesi", data.timeline.filter(row => row.balance != null), "ts", "balance", money,
      row => days({date: row.ts.slice(0, 10)})), bars("Kasa farkları", data.cash_days.filter(row => row.cash_diff != null),
      "business_date", "cash_diff", money, row => drill({preset: "custom", start: row.business_date, end: row.business_date}, "shifts")));
    return [optionsRow(button("Gider ekle", () => openQuickPosExpenseModal())), panel("Açılış ve kapanış", daysList),
      panel("Kasa ekstresi", timeline), grid];
  }

  function eggSummary(egg) {
    return `${num(egg.koli)} koli | ${num(egg.pieces)} adet | ${egg.parts_label}`;
  }

  async function products() {
    const [data, eggs] = await Promise.all([request("products"), request("eggs")]);
    const egg = eggs.period_egg;
    const grid = el("div", null, "report-grid");
    grid.append(panel("Yumurta satışı", el("strong", eggSummary(egg)), defs([
      ["Ciro", money(egg.revenue)], ["Maliyet", money(egg.cost)], ["Kâr", money(egg.profit)],
      ["Ortalama koli fiyatı", money(egg.avg_koli_price)], ["Bugün", eggSummary(eggs.today)],
      ["Bu hafta", eggSummary(eggs.week)], ["Bu ay", eggSummary(eggs.month)],
      ["Öğle öncesi", num(eggs.morning_koli) + " koli"], ["Öğle sonrası", num(eggs.afternoon_koli) + " koli"],
      ["Paket içeriği eksik kalem", num(egg.unknown_pack_items)],
    ]), table([["Paket içeriği", row => row[0] + " adet"], ["Satılan paket", row => num(row[1])]], Object.entries(egg.packs))),
    bars("Saatlik yumurta adedi", eggs.hourly, "hour", "egg_pieces", num, hours),
    bars("Günlük koli karşılığı", eggs.daily, "date", "egg_koli", num, days));
    const rows = table([
      ["Ürün", row => button(row.name, () => drill({product: row.name}), "report-link")],
      ["Kategori", row => row.category], ["Miktar", row => num(row.qty)], ["Ciro", row => money(row.revenue)],
      ["Maliyet", row => money(row.cost)], ["Kâr", row => money(row.profit)], ["Marj", row => row.margin == null ? "—" : num(row.margin) + "%"],
      ["Stok", row => num(row.stock)], ["Günlük satış", row => num(row.avg_daily)], ["Stokta kalan gün", row => num(row.days_of_stock)],
      ["Paket", row => row.product_id ? button("Ürünü düzenle", () => openEditProductModal(row.product_id), "report-link") : ""],
    ], data.products);
    return [grid, panel("Ürün performansı", rows)];
  }

  async function staff() {
    const [data, audit] = await Promise.all([request("staff"), request("ledger", {tx_type: "audit", page_size: 40})]);
    return [panel("Çalışan performansı", table([
      ["Çalışan", row => button(row.name, () => drill({staff: row.name}), "report-link")],
      ["Satış", row => row.sales_count], ["Ciro", row => money(row.revenue)], ["Tahsilat", row => money(row.collections)],
      ["Öğle", row => row.midday_reports], ["Gün sonu", row => row.day_close_reports],
      ["İptal", row => row.cancels], ["Düzenleme", row => row.edits],
      ["Kasa açığı", row => money(row.cash_shortage)], ["Kasa fazlası", row => money(row.cash_surplus)],
    ], data.staff)), panel("Denetim kayıtları", table([
      ["Kayıt", row => button(row.receipt_no, () => detail("audit", row.entity_id), "report-link")],
      ["Tarih", row => row.ts], ["Çalışan", row => row.staff], ["İşlem", row => row.product_summary], ["Gerekçe", row => row.note],
    ], audit.rows), button("Tüm denetim kayıtları", () => drill({tx_type: "audit"})))];
  }

  async function forecast() {
    const advice = el("p", null, "report-muted");
    advice.style.whiteSpace = "pre-wrap";
    const run = button("AI analizini çalıştır", async () => {
      run.disabled = true;
      advice.textContent = "Analiz hazırlanıyor…";
      try { advice.textContent = (await request("advisor", {}, true)).analysis; }
      catch (error) { advice.textContent = error.message; }
      finally { run.disabled = false; }
    }, "report-primary");
    const ai = panel("AI Danışmanı", run, advice);
    try {
      const data = await request("forecast");
      const predicted = data.product_demand?.top_predicted_products || [];
      return [ai, panel("Gelecek satış tahmini", el("p", data.ai_insights.strategic_advice), table([
        ["Ürün", row => button(row.name, () => drill({product: row.name}), "report-link")],
        ["Günlük satış tahmini", row => num(row.daily_velocity)],
        ["7 günlük tahmin", row => num(row.predicted_7d)],
        ["30 günlük tahmin", row => num(row.predicted_30d)],
        ["Mevcut stok", row => num(row.stock)],
      ], predicted))];
    } catch (error) {
      return [ai, panel("Gelecek satış tahmini", el("p", error.message))];
    }
  }

  async function cleaning() {
    const date = el("input");
    date.type = "date";
    date.setAttribute("aria-label", "Temizlik raporu tarihi");
    const clips = el("div");
    const confirmations = el("div");
    async function readLocal(path) {
      const response = await fetchWithAuth(`/api/camera/${path}?date=${encodeURIComponent(date.value)}`, {cache: "no-store"});
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.message || "Temizlik kaydı yüklenemedi.");
      return data;
    }
    const update = async () => {
      clips.replaceChildren(el("p", "Kamera kayıtları yükleniyor…", "report-muted"));
      const loaded = await Promise.allSettled([readLocal("cleaning"), readLocal("cleaning-confirmations")]);
      const [videos, reports] = loaded;
      if (videos.status === "fulfilled") {
        clips.replaceChildren(table([
          ["Saat", row => row.occurred_at],
          ["Algılama", row => row.summary],
          ["Kayıt", row => row.available ? button("İzle", () => {
            const player = el("video");
            player.controls = true;
            player.style.maxWidth = "100%";
            player.src = '/api/camera/media/' + row.clip_rel.split('/').map(encodeURIComponent).join('/');
            if (!dialog.open) dialog.showModal();
            detailBody.replaceChildren(panel(row.occurred_at, player));
          }, "report-link") : "Saklama süresi dolmuş"],
        ], videos.value.clips));
      } else clips.replaceChildren(el("p", videos.reason.message, "report-alert"));
      if (reports.status === "fulfilled") {
        const clock = new Intl.DateTimeFormat("tr-TR", {timeZone: "Europe/Istanbul", dateStyle: "short", timeStyle: "short"});
        confirmations.replaceChildren(table([
          ["Tur", row => row.name], ["Tamamlandı", row => clock.format(row.acceptedAt)],
        ], reports.value.confirmations));
      } else confirmations.replaceChildren(el("p", reports.reason.message, "report-alert"));
    };
    date.addEventListener("change", update);
    update();
    return [optionsRow(date, button("Yenile", update)), panel("Kamera tarafından algılanan temizlik", clips),
      panel("Çalışanın tamamladığı hatırlatmalar", confirmations)];
  }

  async function pcArchive() {
    async function archiveRequest(date) {
      const url = '/api/desktop/daily-sales-archive' + (date ? '?date=' + encodeURIComponent(date) : '');
      const response = await fetchWithAuth(url, {cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.message || "PC arşivi okunamadı.");
      return data;
    }
    const index = await archiveRequest();
    if (!index.dates.length) {
      return [panel("PC Satış Arşivi", el("p",
        "Henüz yerel arşiv kaydı yok. Patron oturumu açıkken güncel günler otomatik kaydedilir."))];
    }
    const dates = select(Object.fromEntries(index.dates.map(day => [day, day])), index.dates[0]);
    dates.setAttribute("aria-label", "Arşiv tarihi");
    const content = el("div");
    async function showDay() {
      try {
        const data = await archiveRequest(dates.value);
        content.replaceChildren(defs([
          ["Ciro", money(data.metrics.revenue)], ["Gider", money(data.metrics.total_expenses)],
          ["Yumurta", eggSummary(data.metrics.egg)],
          ["PC’ye kaydedilme", new Date(data.saved_at).toLocaleString("tr-TR", {timeZone: "Europe/Istanbul"})],
        ]), table([
          ["Tarih / saat", row => row.ts], ["Tür", row => row.type_label],
          ["Açıklama", row => row.product_summary], ["Ödeme", row => methods[row.payment_method] || row.payment_method],
          ["Tutar", row => money(row.amount)], ["Kasa etkisi", row => money(row.cash_effect)],
        ], data.rows));
      } catch (error) {
        content.replaceChildren(el("p", error.message, "report-alert"));
      }
    }
    dates.addEventListener("change", showDay);
    await showDay();
    return [panel("PC Satış Arşivi", dates, content)];
  }

  function shiftDetails(data) {
    const report = data.report;
    const changes = table([
      ["Kalem", row => names[row.key] || row.key], ["Arşiv", row => fmt(row.key, row.frozen)],
      ["Güncel", row => fmt(row.key, row.live)], ["Fark", row => fmt(row.key, row.diff)],
    ], Object.keys(names).filter(key => key in report).map(key => ({
      key, frozen: report[key], live: data.live[key], diff: data.diffs[key]?.diff,
    })));
    const result = [panel(report.report_no, defs([
      ["Tür", reportType(report.report_type)], ["Çalışan", report.created_by], ["Rapor zamanı", report.created_at],
      ["Kapsam", `${report.period_start} – ${report.period_end}`], ["Çalışan notu", report.staff_note || "—"],
      ["Alt çekmece", money(report.lower_drawer_cash)], ["Üst çekmece", money(report.upper_drawer_cash)],
    ])), panel("Arşiv ve güncel hesaplama", changes)];
    result.push(panel("Rapor ürünleri", table([
      ["Ürün", row => row.product_name], ["Miktar", row => num(row.qty)], ["Tutar", row => money(row.subtotal)],
    ], data.snapshot.products || [])));
    const movements = Object.entries(data.snapshot.transactions || {}).flatMap(([type, records]) =>
      records.map(row => ({
        row, type, ts: row.sold_at || row.tx_date || row.movement_date || row.refunded_at || row.expense_date,
        amount: row.total_amount ?? row.amount ?? row.total_refund_amount ?? (row.amount_kurus == null ? null : row.amount_kurus / 100),
      }))).sort((a, b) => String(a.ts).localeCompare(String(b.ts)));
    result.push(panel("Arşivlenen işlemler", table([
      ["No", item => item.row.receipt_no || item.row.id], ["Zaman", item => item.ts],
      ["Açıklama", item => item.row.description || item.row.title || item.row.tx_type || item.row.note || item.row.payment_method],
      ["Tutar", item => money(item.amount)], ["Durum", item => statusText(item.row.status)],
    ], movements)));
    if (data.edited_after_report.length) result.push(panel("Rapor sonrası değişiklikler",
      ...data.edited_after_report.map(row => button(`#${row.receipt_no || row.id} · ${row.edited_at}`, () => detail("sale", row.id)))));
    return result;
  }

  function saleDetails(data) {
    const sale = data.sale;
    const actions = optionsRow();
    if (sale.status !== "cancelled") actions.append(
      button("Ödeme / tutar", () => { dialog.close(); openEditRecentSaleModal(sale.id, {...sale, items: data.items}); }),
      button("Tarih / saat", () => { dialog.close(); openEditSaleDatetimeModal(sale.id, sale.sold_at, sale.total_amount, sale.customer_name); }),
      button("Satışı iptal et", () => { dialog.close(); promptCancelRecord("sale", sale.id, sale.sold_at, sale.total_amount); }),
    );
    if (desktop) {
      actions.append(button("📹 Satış Anı Kaydını İzle", () => {
        if (typeof window.openGallusSaleCameraVideo === "function") {
          window.openGallusSaleCameraVideo({
            saleId: sale.id,
            receiptNo: sale.receipt_no,
            soldAt: sale.sold_at,
            label: sale.receipt_no ? `#${sale.receipt_no}` : `#${sale.id}`,
          });
        }
      }));
    }
    return [panel(`Satış #${sale.receipt_no || sale.id}`, defs([
      ["Zaman", sale.sold_at], ["Çalışan", sale.created_by], ["Müşteri", sale.customer_name],
      ["Durum", statusText(sale.status)], ["Tutar", money(sale.total_amount)], ["Maliyet", money(data.cost)],
      ["Brüt kâr", money(data.profit)], ["Ödeme", methods[sale.payment_method] || sale.payment_method],
      ["Not", sale.note], ["İptal gerekçesi", sale.cancel_reason],
    ]), actions), panel("Satış kalemleri", table([
      ["Ürün", row => row.product_name], ["Miktar", row => num(row.quantity)], ["Birim maliyet", row => money(row.unit_cost)],
      ["Tutar", row => money(row.subtotal)],
    ], data.items)), panel("Denetim", table([
      ["İşlem", row => button(row.action, () => detail("audit", row.id), "report-link")],
      ["Tarih", row => row.created_at], ["Çalışan", row => row.actor_name], ["Gerekçe", row => row.reason],
    ], data.audit))];
  }

  async function detail(entity, id) {
    if (!dialog.open) dialog.showModal();
    detailBody.replaceChildren(el("p", "Detay yükleniyor…"));
    const current = ++detailSequence;
    try {
      const data = await request(`detail/${entity}/${id}`);
      if (current !== detailSequence) return;
      if (entity === "shift_report") detailBody.replaceChildren(...shiftDetails(data));
      else if (entity === "sale") detailBody.replaceChildren(...saleDetails(data));
      else {
        const row = data.record;
        const keyLabels = {created_at: "Kayıt zamanı", actor_name: "Kullanıcı", action: "İşlem", entity_type: "Kayıt türü",
          entity_id: "Kayıt no", reason: "Gerekçe", note: "Not", amount: "Tutar", movement_date: "Hareket zamanı",
          payment_method: "Ödeme", status: "Durum", title: "Başlık", description: "Açıklama", customer_name: "Müşteri"};
        const info = defs(Object.entries(keyLabels).filter(([key]) => row[key] != null).map(([key, label]) => [label, row[key]]));
        detailBody.replaceChildren(panel("İşlem detayı", info));
        if (entity === "cash_movement" && row.category === "patron_cekis" && row.status === "active") {
          detailBody.append(withdrawalEditor(row));
        }
        for (const [key, label] of [["old_value", "Önceki değer"], ["new_value", "Yeni değer"], ["items_json", "Kalemler"]]) {
          if (row[key]) {
            let readable = row[key];
            try { readable = JSON.stringify(JSON.parse(readable), null, 2); } catch (_) { /* Plain text. */ }
            detailBody.append(panel(label, el("pre", readable)));
          }
        }
      }
    } catch (error) {
      if (current === detailSequence) detailBody.replaceChildren(el("p", error.message));
    }
  }

  function withdrawalEditor(row) {
    const form = el("form");
    const fields = el("div", null, "report-filter-grid");
    const amount = el("input");
    amount.type = "number";
    amount.min = "0.01";
    amount.step = "0.01";
    amount.value = row.amount;
    const description = el("input");
    description.value = row.description;
    const reason = el("input");
    for (const [label, input] of [["Tutar", amount], ["Açıklama", description], ["Düzenleme gerekçesi", reason]]) {
      const wrap = el("label", label);
      input.required = true;
      wrap.append(input);
      fields.append(wrap);
    }
    const submit = button("Değişikliği kaydet", () => {}, "report-primary");
    submit.type = "submit";
    const status = el("p", null, "report-alert");
    form.append(fields, submit, status);
    form.addEventListener("submit", async event => {
      event.preventDefault();
      submit.disabled = true;
      const payload = {amount: amount.valueAsNumber, description: description.value, reason: reason.value};
      try {
        const send = async () => {
          const response = await fetchWithAuth(`/api/cash-movements/${row.id}`, {
            method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
          });
          return response.json();
        };
        let result = await send();
        if (result.requires_confirmation && window.confirm(result.message)) {
          payload.confirm_high_amount = true;
          result = await send();
        }
        if (!result.ok) throw new Error(result.message);
        dialog.close();
        window.ReportingCenter.refresh();
        showToast(result.message);
      } catch (error) {
        status.textContent = error.message;
      } finally {
        submit.disabled = false;
      }
    });
    return panel("Patron nakit alımını düzenle", form);
  }

  let detailSequence = 0;
  const loaders = {overview, ledger, shifts, cash, products, staff, forecast, cleaning, pcArchive};
  async function load({quiet = false} = {}) {
    const sequence = ++state.sequence;
    if (!quiet) body.replaceChildren(el("p", "Rapor yükleniyor…", "report-muted"));
    try {
      const nodes = await loaders[state.tab]();
      if (sequence === state.sequence) body.replaceChildren(...nodes);
    } catch (error) {
      if (sequence === state.sequence) body.replaceChildren(el("p", error.message, "report-alert"), button("Yeniden dene", () => load()));
    }
  }

  function open(tab = state.tab) {
    if (!loaders[tab]) return;
    if (state.tab !== tab) state.page = 1;
    state.tab = tab;
    [...nav.children].forEach((node, index) => {
      if (Object.keys(tabs)[index] === tab) node.setAttribute("aria-current", "page");
      else node.removeAttribute("aria-current");
    });
    exports.replaceChildren();
    if (tab !== "forecast" && tab !== "cleaning" && tab !== "pcArchive") for (const [format, label] of [["xlsx", "Excel"], ["csv", "CSV"], ["print", "PDF / A4"]]) {
      exports.append(button(label, () => exportReport(format)));
    }
    load();
  }

  window.ReportingCenter = {open, refresh: () => {
    cache.clear();
    if (root.offsetParent && state.tab !== "forecast") load({quiet: true});
  }};
  setInterval(() => {
    if (root.offsetParent && !document.hidden && !dialog.open && state.tab !== "forecast" && state.tab !== "cleaning" && state.tab !== "pcArchive" && !root.contains(document.activeElement)) {
      load({quiet: true});
    }
  }, 30000);
})();
