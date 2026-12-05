// Minimal, safe Markdown → HTML for the /blog surface. We render only the
// subset our own generator emits (headings, paragraphs, lists, bold/italic,
// links, inline code). HTML is escaped first, so even though the input is our
// own generated content, a stray tag can never inject markup.

function esc(s: string): string {
  return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

function inline(s: string): string {
  // links [text](url) — only http(s) and relative paths
  s = s.replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+|\/[^\s)]*)\)/g,
    (_m, t, u) =>
      `<a href="${u}" class="text-cyan-400 hover:underline">${t}</a>`,
  );
  s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[^*])\*([^*]+)\*/g, "$1<em>$2</em>");
  s = s.replace(
    /`([^`]+)`/g,
    '<code class="rounded bg-white/10 px-1">$1</code>',
  );
  return s;
}

export function renderMarkdown(md: string): string {
  const lines = esc(md).split(/\r?\n/);
  const html: string[] = [];
  let listOpen = false;
  const closeList = () => {
    if (listOpen) {
      html.push("</ul>");
      listOpen = false;
    }
  };

  for (const raw of lines) {
    const line = raw.trimEnd();
    if (!line.trim()) {
      closeList();
      continue;
    }
    const h = line.match(/^(#{1,4})\s+(.*)$/);
    if (h) {
      closeList();
      const level = Math.min(h[1].length + 1, 4); // ## → h3 etc.
      html.push(
        `<h${level} class="mt-6 mb-2 font-semibold text-white">${inline(h[2])}</h${level}>`,
      );
      continue;
    }
    const li = line.match(/^[-*]\s+(.*)$/);
    if (li) {
      if (!listOpen) {
        html.push('<ul class="my-3 list-disc space-y-1 pl-6">');
        listOpen = true;
      }
      html.push(`<li>${inline(li[1])}</li>`);
      continue;
    }
    closeList();
    html.push(
      `<p class="my-3 leading-relaxed text-gray-300">${inline(line)}</p>`,
    );
  }
  closeList();
  return html.join("\n");
}
