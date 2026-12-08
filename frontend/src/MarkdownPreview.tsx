import React from 'react'

const SAFE_URL = /^(https?:\/\/|\/api\/v1\/attachments\/)/i

function inline(text: string, key: number) {
  const nodes: React.ReactNode[] = []
  const pattern = /(`[^`]+`)|(\*\*[^*]+\*\*)|(\*[^*]+\*)|(\[([^\]]+)\]\(([^)\s]+)\))|(!\[([^\]]*)\]\(([^)\s]+)\))/g
  let last = 0
  let match: RegExpExecArray | null
  while ((match = pattern.exec(text))) {
    if (match.index > last) nodes.push(text.slice(last, match.index))
    const token = match[0]
    if (token.startsWith('`')) nodes.push(<code key={key++}>{token.slice(1, -1)}</code>)
    else if (token.startsWith('**')) nodes.push(<strong key={key++}>{token.slice(2, -2)}</strong>)
    else if (token.startsWith('*')) nodes.push(<em key={key++}>{token.slice(1, -1)}</em>)
    else if (token.startsWith('![')) {
      const url = match[9] ?? ''
      nodes.push(SAFE_URL.test(url) ? <img key={key++} src={url} alt={match[8] ?? ''} style={{maxWidth:'100%',maxHeight:320}} /> : <span key={key++}>[图片]</span>)
    } else {
      const url = match[6] ?? ''
      nodes.push(SAFE_URL.test(url) ? <a key={key++} href={url} target="_blank" rel="noreferrer">{match[5]}</a> : <span key={key++}>{match[5]}</span>)
    }
    last = pattern.lastIndex
  }
  if (last < text.length) nodes.push(text.slice(last))
  return nodes
}

export function MarkdownPreview({text}:{text:string}) {
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  const blocks: React.ReactNode[] = []
  let i = 0
  let key = 0
  while (i < lines.length) {
    const line = lines[i]
    if (/^```/.test(line)) {
      const code: string[] = []
      i++
      while (i < lines.length && !/^```/.test(lines[i])) code.push(lines[i++])
      if (i < lines.length) i++
      blocks.push(<pre key={key++} style={{whiteSpace:'pre-wrap',overflowWrap:'anywhere',background:'var(--app-subtle)',padding:8,borderRadius:6}}><code>{code.join('\n')}</code></pre>)
      continue
    }
    if (/^\s*$/.test(line)) { i++; continue }
    const heading = /^(#{1,6})\s+(.*)$/.exec(line)
    if (heading) {
      const level = Math.min(5, heading[1].length + 2)
      blocks.push(React.createElement('h' + level, {key:key++}, inline(heading[2], 0)))
      i++; continue
    }
    if (/^\s*>\s?/.test(line)) {
      const quote: string[] = []
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) quote.push(lines[i++].replace(/^\s*>\s?/, ''))
      blocks.push(<blockquote key={key++} style={{margin:'6px 0',paddingLeft:10,borderLeft:'3px solid var(--app-border)'}}>{inline(quote.join(' '),0)}</blockquote>)
      continue
    }
    const list = /^\s*([-*+]|\d+\.)\s+/.exec(line)
    if (list) {
      const ordered = /\d+\./.test(list[1])
      const items: string[] = []
      while (i < lines.length && /^\s*([-*+]|\d+\.)\s+/.test(lines[i])) items.push(lines[i++].replace(/^\s*([-*+]|\d+\.)\s+/, ''))
      blocks.push(React.createElement(ordered ? 'ol' : 'ul', {key:key++},
        items.map((item, index) => <li key={index}>{inline(item, 0)}</li>)))
      continue
    }
    const paragraph: string[] = []
    while (i < lines.length && lines[i].trim() && !/^(#{1,6})\s|^```|^\s*>\s?|^\s*([-*+]|\d+\.)\s+/.test(lines[i])) paragraph.push(lines[i++])
    blocks.push(<p key={key++} style={{margin:'6px 0'}}>{inline(paragraph.join(' '), 0)}</p>)
  }
  if (!blocks.length) return <span style={{color:'var(--app-text-secondary)'}}>暂无内容</span>
  return <div className="markdown-preview">{blocks}</div>
}
