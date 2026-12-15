'use strict';

export function escapeHtml(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function isLikelyFileTarget(href) {
  if (!href) return false;
  if (/^file:/i.test(href)) return true;
  if (/^(?:https?|mailto|javascript|data):/i.test(href) || href.startsWith('#')) return false;
  return /[./\\]/.test(href) && !/\s/.test(href);
}

function renderInline(raw) {
  let out = '';
  const codeParts = String(raw).split(/`([^`\n]+)`/);
  for (let i = 0; i < codeParts.length; i++) {
    if (i % 2 === 1) {
      const token = codeParts[i];
      if (
        /^(?:file:\/\/\/[^\s]+|(?:[A-Za-z]:[\\/])?[\w./\\-]+\.[A-Za-z0-9]{1,12}(?:#L\d+(?:-L?\d+)?|:\d+(?::\d+)?)?)$/.test(
          token.trim(),
        )
      ) {
        const clean = token.trim();
        out += `<a class="file-ref-link inline-code" href="#" data-file-path="${escapeHtml(clean)}" title="在旁侧预览文件">${escapeHtml(
          clean,
        )}</a>`;
      } else {
        out += `<code class="inline-code">${escapeHtml(token)}</code>`;
      }
    } else {
      let s = escapeHtml(codeParts[i]);
      // Markdown links: [label](target)
      s = s.replace(/\[([^\]\n]+)\]\(([^)\s]+)\)/g, (_, label, rawHref) => {
        const href = rawHref.replace(/&amp;/g, '&');
        if (/^https?:\/\//i.test(href)) {
          return `<a class="ext-link" href="${escapeHtml(href)}" target="_blank" rel="noopener noreferrer">${label}</a>`;
        }
        if (isLikelyFileTarget(href)) {
          return `<a class="file-ref-link" href="#" data-file-path="${escapeHtml(href)}" title="预览文件 ${escapeHtml(
            href,
          )}">${label}</a>`;
        }
        if (/^#message-\d+$/.test(href)) {
          const id = href.slice(9);
          return `<a class="ref-chip" href="${href}" data-ref="${id}">${label}</a>`;
        }
        return `${label} (${rawHref})`;
      });
      // Bare file:/// links
      s = s.replace(/(^|[\s(（])(file:\/\/\/[^\s)）<>]+)/gi, (_, pre, uri) => {
        const clean = uri.replace(/&amp;/g, '&');
        return `${pre}<a class="file-ref-link" href="#" data-file-path="${escapeHtml(clean)}" title="预览文件">${escapeHtml(
          clean,
        )}</a>`;
      });
      s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
      s = s.replace(/(^|[\s(（])\*([^*\n]+)\*(?=[\s.,;!?）)]|$)/g, '$1<em>$2</em>');
      s = s.replace(
        /(^|[^\w&])#(\d{1,12})\b/g,
        '$1<a class="ref-chip" href="#message-$2" data-ref="$2" title="跳转到发言 #$2">#$2</a>',
      );
      out += s;
    }
  }
  return out;
}

function isTableSeparator(line) {
  return /^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(line);
}

function splitTableRow(line) {
  return line
    .trim()
    .replace(/^\|/, '')
    .replace(/\|$/, '')
    .split('|')
    .map((cell) => cell.trim());
}

function renderBlocks(text) {
  const lines = String(text || '').replace(/\r\n?/g, '\n').split('\n');
  const html = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i++;
      continue;
    }

    // Headings
    const heading = line.match(/^(#{1,4})\s+(.+)$/);
    if (heading) {
      const level = heading[1].length;
      html.push(`<h${level}>${renderInline(heading[2].trim())}</h${level}>`);
      i++;
      continue;
    }

    // Pipe table
    if (line.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].includes('|') && lines[i].trim()) {
        rows.push(splitTableRow(lines[i]));
        i++;
      }
      html.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${headers
          .map((h) => `<th>${renderInline(h)}</th>`)
          .join('')}</tr></thead><tbody>${rows
          .map(
            (r) =>
              `<tr>${headers
                .map((_, idx) => `<td>${renderInline(r[idx] ?? '')}</td>`)
                .join('')}</tr>`,
          )
          .join('')}</tbody></table></div>`,
      );
      continue;
    }

    // Blockquote
    if (/^\s*>\s?/.test(line)) {
      const quoteLines = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) {
        quoteLines.push(lines[i].replace(/^\s*>\s?/, ''));
        i++;
      }
      html.push(`<blockquote>${quoteLines.map(renderInline).join('<br />')}</blockquote>`);
      continue;
    }

    // Unordered list
    if (/^\s*[-*•]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*•]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*[-*•]\s+/, ''));
        i++;
      }
      html.push(`<ul>${items.map((it) => `<li>${renderInline(it)}</li>`).join('')}</ul>`);
      continue;
    }

    // Ordered list
    if (/^\s*\d+[.)]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
        items.push(lines[i].replace(/^\s*\d+[.)]\s+/, ''));
        i++;
      }
      html.push(`<ol>${items.map((it) => `<li>${renderInline(it)}</li>`).join('')}</ol>`);
      continue;
    }

    // Paragraph (stop before blank line or structural block)
    const para = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^#{1,4}\s+/.test(lines[i]) &&
      !/^\s*>\s?/.test(lines[i]) &&
      !/^\s*[-*•]\s+/.test(lines[i]) &&
      !/^\s*\d+[.)]\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      para.push(lines[i]);
      i++;
    }
    html.push(`<p>${para.map(renderInline).join('<br />')}</p>`);
  }

  return html.join('');
}

export function renderMarkdown(text) {
  const src = String(text || '').replace(/\r\n?/g, '\n');
  const fence = /```([A-Za-z0-9_+-]*)[ \t]*\n([\s\S]*?)```/g;
  const out = [];
  let cursor = 0;
  let match;

  while ((match = fence.exec(src)) !== null) {
    if (match.index > cursor) {
      out.push(renderBlocks(src.slice(cursor, match.index)));
    }
    const lang = match[1] || 'text';
    const code = match[2].replace(/\n$/, '');
    out.push(
      `<div class="code-block"><div class="code-block-head"><span class="mono">${escapeHtml(
        lang,
      )}</span><button type="button" class="code-copy-btn" data-copy-code>复制</button></div><pre><code>${escapeHtml(
        code,
      )}</code></pre></div>`,
    );
    cursor = fence.lastIndex;
  }

  if (cursor < src.length) {
    out.push(renderBlocks(src.slice(cursor)));
  }

  return out.join('');
}
