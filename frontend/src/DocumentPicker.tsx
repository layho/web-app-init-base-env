import {useState} from 'react'
import {Alert, Button, Space, Tag, Typography, Upload} from 'antd'

export type DevelopmentDocumentInput = {name: string; content: string}

const MAX_FILES = 3
const MAX_PDF = 4 * 1024 * 1024
const MAX_HTML = 1536 * 1024
const MAX_TOTAL = 8 * 1024 * 1024

function toBase64(bytes: Uint8Array) {
  let binary = ''
  for (let offset = 0; offset < bytes.length; offset += 0x1000) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + 0x1000))
  }
  return btoa(binary)
}

export function readDocument(file: File) {
  const name = (file.name.split(/[/\\]/).pop() || '').trim()
  const suffix = name.toLowerCase().split('.').pop()
  if (!name || !suffix || !['pdf', 'html', 'htm'].includes(suffix)) {
    return Promise.reject(new Error('仅支持 PDF 架构文稿或 HTML 原型'))
  }
  const html = suffix !== 'pdf'
  if (file.size <= 0 || file.size > (html ? MAX_HTML : MAX_PDF)) {
    return Promise.reject(new Error(html ? 'HTML 原型不得超过 1.5MB' : '单个开发文档不得超过 4MB'))
  }
  return file.arrayBuffer().then(buffer => {
    const bytes = new Uint8Array(buffer)
    if (!html) {
      const magic = String.fromCharCode(...bytes.subarray(0, 5))
      if (magic !== '%PDF-') throw new Error('仅支持 PDF 架构文稿或 HTML 原型')
    } else {
      let sample = ''
      try {
        sample = new TextDecoder('utf-8', {fatal: true}).decode(bytes.subarray(0, Math.min(bytes.length, 8000))).trim().toLowerCase()
      } catch {
        throw new Error('HTML 必须是 UTF-8 文本')
      }
      if (sample.startsWith('<svg') || sample.startsWith('<?xml')) throw new Error('仅支持 HTML 原型，不支持 SVG')
      if (!/<(?:!doctype\s+html|html|body|head|main|div|section|form|header|nav)\b/.test(sample)) {
        throw new Error('不是可阅读的 HTML 原型')
      }
    }
    return {name, content: toBase64(bytes), bytes: bytes.length}
  })
}

export function DocumentPicker({value = [], onChange = () => undefined, disabled = false}: {
  value?: DevelopmentDocumentInput[]
  onChange?: (value: DevelopmentDocumentInput[]) => void
  disabled?: boolean
}) {
  const [error, setError] = useState('')
  const [reading, setReading] = useState(false)
  async function add(files: File[]) {
    if (disabled || reading) return
    setError('')
    if (value.length + files.length > MAX_FILES) {
      setError('最多上传 3 个开发文档')
      return
    }
    setReading(true)
    try {
      const encoded = []
      for (const file of files) encoded.push(await readDocument(file))
      const estimate = (content: string) => Math.floor(content.length * 3 / 4)
      const total = [...value, ...encoded].reduce((sum, file) => sum + estimate(file.content), 0)
      if (total > MAX_TOTAL) {
        setError('开发文档总大小不得超过 8MB')
        return
      }
      onChange([...value, ...encoded.map(({name, content}) => ({name, content}))])
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : '读取文档失败，请重新选择')
    } finally {
      setReading(false)
    }
  }
  return <Space direction="vertical" style={{width: '100%'}}>
    <Upload.Dragger multiple accept=".pdf,.html,.htm,application/pdf,text/html" showUploadList={false} disabled={disabled || reading}
      beforeUpload={(_, batch) => { if (_ === batch[0]) void add(batch); return false }}>
      <Typography.Text>{reading ? '读取文档中…' : '点击或拖入 PDF 架构文稿、原型 HTML'}</Typography.Text>
    </Upload.Dragger>
    <Typography.Text type="secondary">最多 3 个。全文会保存。提示词只放能提取的文本，多个文件共享 12KB，超出部分只保留摘录。</Typography.Text>
    {error && <Alert type="error" message={error} />}
    <Space direction="vertical" style={{width: '100%'}}>
      {value.map((file, index) => <Space key={`${file.name}-${index}`} wrap>
        <Tag>{file.name.toLowerCase().endsWith('.pdf') ? 'PDF' : 'HTML'}</Tag>
        <Typography.Text>{file.name}</Typography.Text>
        <Button size="small" danger disabled={disabled || reading} onClick={() => onChange(value.filter((_, item) => item !== index))}>删除</Button>
      </Space>)}
    </Space>
  </Space>
}
