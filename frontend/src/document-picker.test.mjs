import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { after, test } from 'node:test'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { createServer } from 'vite'

const server = await createServer({ server: { middlewareMode: true, hmr: false }, appType: 'custom' })
after(() => server.close())
const { DocumentPicker, readDocument } = await server.ssrLoadModule('/src/DocumentPicker.tsx')

test('document picker says the full file is stored and the prompt shares 12KB', () => {
  const html = renderToStaticMarkup(createElement(DocumentPicker, {
    value: [{ name: '架构.pdf', content: 'JVBERg==' }, { name: '原型.html', content: 'PGh0bWw+' }],
    onChange: () => undefined,
  }))
  assert.match(html, /PDF 架构文稿、原型 HTML/)
  assert.match(html, /全文会保存/)
  assert.match(html, /共享 12KB/)
  assert.match(html, /架构\.pdf/)
  assert.match(html, /原型\.html/)
  assert.match(html, />PDF</)
  assert.match(html, />HTML</)
})

test('requirement form keeps the development document field', () => {
  const source = readFileSync(new URL('./main.tsx', import.meta.url), 'utf8')
  assert.match(source, /name="documents"/)
  assert.match(source, /PDF 架构设计或原型 HTML/)
  assert.match(source, /全文已保存，提取出的文本可以放进提示词/)
  assert.match(source, /提示词只有共享 12KB 摘录，不是全文/)
  assert.match(source, /没有可提取的文本层，提示词里没有正文/)
})

function uploaded(contents, name) {
  const bytes = new TextEncoder().encode(contents)
  return {
    name,
    size: bytes.length,
    arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength),
  }
}

test('reader accepts a PDF and an HTML prototype and rejects other files', async () => {
  const pdf = uploaded('%PDF-1.4\n%%EOF\n', '架构.pdf')
  const html = uploaded('<!DOCTYPE html><html><body><div>卡片</div></body></html>', '原型.html')
  const svg = uploaded('<svg xmlns="http://www.w3.org/2000/svg"></svg>', '图.svg')
  const script = uploaded('<script>alert(1)</script>', '原型.html')
  assert.equal((await readDocument(pdf)).name, '架构.pdf')
  assert.match((await readDocument(html)).content, /^[A-Za-z0-9+/]+={0,2}$/)
  await assert.rejects(readDocument(svg), /PDF 架构文稿或 HTML 原型/)
  await assert.rejects(readDocument(script), /不是可阅读的 HTML 原型/)
})
