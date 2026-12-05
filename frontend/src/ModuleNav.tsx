import { useEffect, useRef, useState } from 'react'
import { Alert, Card, Table, Typography } from 'antd'
import { moduleRows } from './module-nav.mjs'
import type { ModuleRow } from './module-nav.d.mts'

type Load = (signal: AbortSignal) => Promise<unknown>

export function ModuleNav({ load }: { load: Load }) {
  const generation = useRef(0)
  const loadRef = useRef(load)
  const [view, setView] = useState(moduleRows(null))
  const [loading, setLoading] = useState(true)
  loadRef.current = load

  useEffect(() => {
    const current = ++generation.current
    const controller = new AbortController()
    setLoading(true)
    loadRef.current(controller.signal).then(
      payload => {
        if (generation.current !== current) return
        setView(moduleRows(payload))
      },
      () => {
        if (generation.current !== current) return
        setView(moduleRows(null))
      },
    ).finally(() => {
      if (generation.current === current) setLoading(false)
    })
    return () => {
      generation.current += 1
      controller.abort()
    }
  }, [])

  return <Card title="业务模块">
    <Typography.Paragraph type="secondary">
      菜单只投影启动时密封的静态登记。隐藏或展示这一页不授予模块接口权限；每个请求仍由会话授权。本页不能注册、上传或热插拔模块。
    </Typography.Paragraph>
    {view.state === 'unknown' && !loading && <Alert type="warning" message="模块登记未知。未收到密封清单。" />}
    {view.state === 'empty' && !loading && <Alert type="info" message="未登记业务模块。" />}
    {view.state === 'ready' && <Table<ModuleRow>
      size="small" pagination={false} rowKey="id" dataSource={view.rows}
      columns={[
        { title: '模块', dataIndex: 'id' },
        { title: '版本', dataIndex: 'version' },
        { title: 'SDK', dataIndex: 'sdk', width: 80 },
      ]}
    />}
  </Card>
}
