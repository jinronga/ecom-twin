// 控制台和桌面小人共用：审批卡、附件。只用原生 DOM，内容一律 textContent，不拼 HTML
(() => {
  const node = (tag, cls, text) => Object.assign(document.createElement(tag), { className: cls || "", textContent: text ?? "" });
  const button = (cls, text, onclick) => Object.assign(node("button", cls, text), { type: "button", onclick });

  const MAX_FILES = 6, MAX_ONE = 20 << 20, MAX_ALL = 40 << 20;
  const ACCEPT = ".png,.jpg,.jpeg,.webp,.gif,.pdf,.xlsx,.csv,.tsv,.txt,.md,.json";
  const TYPES = new RegExp(`(${ACCEPT.replaceAll(".", "\\.").replaceAll(",", "|")})$`, "i");

  /** 待发送的附件条：box 是放小标签的容器，onchange 在增减后调用。 */
  function attachments(box, { say, onchange = () => {} }) {
    let list = [];
    const draw = () => {
      box.hidden = !list.length;
      box.replaceChildren(...list.map((f) => { const b = button("tw-file", `${f.name} ×`, () => { list = list.filter((x) => x !== f); draw(); }); b.title = "点一下拿掉"; return b; }));
      onchange();
    };
    const add = (files) => {
      for (const f of files) {
        // 截图粘贴进来都叫 image.png，加个时间免得分不清
        const file = f.name === "image.png" ? new File([f], `截图-${new Date().toTimeString().slice(0, 8).replaceAll(":", "")}.png`, { type: f.type }) : f;
        if (!TYPES.test(file.name)) say(`「${file.name}」收不了：只支持图片、PDF、Excel（xlsx）、CSV 和文本文件`);
        else if (file.size > MAX_ONE) say(`「${file.name}」超过 20 MB`);
        else if (list.length >= MAX_FILES) { say(`一次最多 ${MAX_FILES} 个文件`); break; }
        else if (list.reduce((n, x) => n + x.size, file.size) > MAX_ALL) { say("附件加起来超过 40 MB"); break; }
        else list.push(file);
      }
      draw();
    };
    const read = (file) => new Promise((ok, bad) => { const r = new FileReader(); r.onload = () => ok({ name: file.name, data: r.result.slice(r.result.indexOf(",") + 1) }); r.onerror = () => bad(new Error(`读不到「${file.name}」`)); r.readAsDataURL(file); });
    /** 粘贴、拖进来都收；zone 之外的地方不受影响。 */
    const listen = (zone) => {
      zone.addEventListener("paste", (e) => { if (e.clipboardData?.files.length) { e.preventDefault(); add(e.clipboardData.files); } });
      zone.addEventListener("dragover", (e) => { if ([...e.dataTransfer.types].includes("Files")) e.preventDefault(); });
      zone.addEventListener("drop", (e) => { if (e.dataTransfer.files.length) { e.preventDefault(); add(e.dataTransfer.files); } });
    };
    return { add, listen, get count() { return list.length; }, clear() { list = []; draw(); }, take() { const had = list; list = []; draw(); return had; }, put(files) { list = [...files]; draw(); }, encode: (files = list) => Promise.all(files.map(read)) };
  }

  /** 审批卡。decide(id, {kind, reason, note}) 发请求；批准要点两下，防手滑。 */
  function approvalCard(p, decide, say) {
    const card = node("section", "tw-approval"), facts = (title, rows) => {
      if (!rows.length) return;
      const dl = node("dl"); for (const [k, v] of rows) dl.append(node("dt", "", k), node("dd", "", v));
      card.append(node("h4", "", title), dl);
    };
    card.append(node("strong", "", `${p.id} 等你审批`), node("p", "tw-meta", `${p.shop} · ${p.action} · 风险${p.risk}`), node("p", "", p.rationale));
    if (p.skus.length) {
      const table = node("table"), row = (tag, cells) => { const tr = node("tr"); tr.append(...cells.map((c) => node(tag, "", c))); return tr; };
      const currency = p.skus.find((s) => s.price)?.price.split(" ")[1] || "";      // 币种放表头，窄窗口里一行才放得下
      table.append(row("th", ["SKU", `试算 ${currency}`, "采集箱", "成本", "毛利", "毛利率"]), ...p.skus.map((s) => (s.error ? row("td", [s.sku, `定价失败：${s.error}`, "", "", "", ""]) : row("td", [s.sku, s.price.split(" ")[0], s.listing, s.cost, s.profit, s.margin]))));
      card.append(table);
    }
    facts("依据（代码计算）", p.evidence); facts("后果", p.consequences);
    if (p.expires_at) card.append(node("p", "tw-meta", `有效期到 ${new Date(p.expires_at).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" })}`));
    if (p.need > 1) card.append(node("p", "tw-meta", `风险${p.risk}，要两个人批准，现在 ${p.approvals} 个`));
    if (p.receipt) card.append(node("p", "tw-meta", p.receipt));
    const actions = node("div", "tw-actions"); card.append(actions);
    if (p.locked) { actions.append(node("span", "tw-meta", p.locked)); return card; }
    if (p.deciding) { actions.append(node("span", "tw-meta", "正在处理…")); return card; }
    const send = async (body) => { for (const b of card.querySelectorAll("button")) b.disabled = true; try { await decide(p.id, { ...body, version: p.version }); } catch (e) { say(e.message); for (const b of card.querySelectorAll("button")) b.disabled = false; } };
    let armed = 0;
    const yes = button("tw-yes", "批准", () => {
      if (armed) { clearTimeout(armed); return send({ kind: "approve" }); }
      yes.textContent = "再点一下，确认批准"; armed = setTimeout(() => { armed = 0; yes.textContent = "批准"; }, 4000);
    });
    const no = button("tw-no", "拒绝", () => {
      const note = Object.assign(node("input"), { placeholder: "想让它怎么改（可不填）", maxLength: 300 });
      actions.replaceChildren(node("span", "tw-meta", "哪里不对？"), ...p.reasons.map((r) => button("tw-no", r, () => send({ kind: "reject", reason: r, note: note.value }))), note);
      note.focus();
    });
    actions.append(yes, no);
    return card;
  }
  window.twin = { attachments, approvalCard, ACCEPT };
})();
