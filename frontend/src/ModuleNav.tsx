import { useEffect, useRef, useState } from 'react'
import { Alert, Button, Card, Spin, Table, Typography } from 'antd'
import { moduleRows } from './module-nav.mjs'
import type { ModuleRow } from './module-nav.d.mts'

type Load = (signal: AbortSignal) => Promise<unknown>

export function ModuleNav({ load }: { load: Load }) {
  const generation = useRef(0)
  const loadRef = useRef(load)
  const [view, setView] = useState(moduleRows(null))
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [refresh, setRefresh] = useState(0)
  loadRef.current = load

  useEffect(() => {
    const current = ++generation.current
    const controller = new AbortController()
    setLoading(true)
    setFailed(false)
    loadRef.current(controller.signal).then(
      payload => {
        if (generation.current !== current) return
        setView(moduleRows(payload))
      },
      () => {
        if (generation.current !== current) return
        setView(moduleRows(null))
        setFailed(true)
      },
    ).finally(() => {
      if (generation.current === current) setLoading(false)
    })
    return () => {
      generation.current += 1
      controller.abort()
    }
  }, [refresh])

  return <Card title="业务模块" extra={<Button size="small" loading={loading} onClick={() => setRefresh(value => value + 1)}>刷新</Button>}>
    <Typography.Paragraph type="secondary">
      菜单只投影启动时密封的静态登记。隐藏或展示这一页不授予模块接口权限；每个请求仍由会话授权。本页不能注册、上传或热插拔模块。
    </Typography.Paragraph>
    {loading && <Spin tip="正在读取模块登记"><div style={{minHeight:64}} /></Spin>}
    {failed && !loading && <Alert type="error" showIcon message="模块登记读取失败" description="请刷新重试；读取失败不代表没有登记模块。" />}
    {view.state === 'unknown' && !loading && !failed && <Alert type="warning" message="模块登记未知。未收到有效的密封清单。" />}
    {view.state === 'empty' && !loading && <Alert type="info" message="未登记业务模块。" />}
    {view.state === 'ready' && !loading && <Table<ModuleRow>
      size="small" pagination={false} rowKey="id" dataSource={view.rows}
      columns={[
        { title: '模块', dataIndex: 'id' },
        { title: '版本', dataIndex: 'version' },
        { title: 'SDK', dataIndex: 'sdk', width: 80 },
      ]}
    />}
  </Card>
}
