import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { LogoutOutlined, MenuOutlined, SettingOutlined, UserOutlined, QuestionCircleOutlined, SearchOutlined, RightOutlined } from '@ant-design/icons'
import { Button, Drawer, Dropdown, Empty, Input, Layout, Menu, Modal, Space } from 'antd'
import type { InputRef } from 'antd'
import './workspace.css'
import { workspaceSearch } from './workspace-search'
import type { SearchTask, SearchResult } from './workspace-search'
const { Header, Sider, Content } = Layout
type NavigationItem<Key extends string> = {key:Key;label:string;icon:ReactNode;hidden?:boolean}
type WorkspaceShellProps<Key extends string> = {
  appName:string;brandMark:string;username:string;activePage:Key;
  navigation:readonly NavigationItem<Key>[];onNavigate:(key:Key)=>void;
  searchTasks:readonly SearchTask[];searchStale:boolean;searchIncomplete:boolean;onTaskSearch:(key:string)=>void;
  onLogout:()=>void;onSettings:()=>void;onProfile:()=>void;onHelp:()=>void;logoutDisabled:boolean;headerActions?:ReactNode;children:ReactNode;
}
export function WorkspaceShell<Key extends string>({
  appName,brandMark,username,activePage,navigation,onNavigate,searchTasks,searchStale,searchIncomplete,onTaskSearch,onLogout,onSettings,onProfile,onHelp,logoutDisabled,headerActions,children,
}:WorkspaceShellProps<Key>) {
  const [narrow,setNarrow]=useState(()=>typeof window!=='undefined'&&window.matchMedia('(max-width: 900px)').matches)
  const [medium,setMedium]=useState(()=>typeof window!=='undefined'&&window.matchMedia('(max-width: 1200px)').matches)
  const [mobileOpen,setMobileOpen]=useState(false)
  const [quickOpen,setQuickOpen]=useState(false)
  const [quickQuery,setQuickQuery]=useState('')
  const quickTrigger=useRef<HTMLButtonElement>(null)
  const quickInput=useRef<InputRef>(null)
  const searchResults=workspaceSearch(quickQuery,navigation.filter(item=>!item.hidden),searchTasks)
  function openSearch(){setQuickQuery('');setQuickOpen(true)}
  function chooseSearch(result:SearchResult<Key>){setQuickOpen(false);if(result.kind==='page')onNavigate(result.key);else onTaskSearch(result.key)}
  useEffect(()=>{const keydown=(e:KeyboardEvent)=>{if((e.metaKey||e.ctrlKey)&&e.key.toLowerCase()==='k'&&!e.repeat){if(document.querySelector('[aria-modal="true"]'))return;e.preventDefault();quickTrigger.current?.click()}};window.addEventListener('keydown',keydown);return()=>window.removeEventListener('keydown',keydown)},[])
  useEffect(()=>{
    const rail=window.matchMedia('(max-width: 900px)')
    const mobile=window.matchMedia('(max-width: 600px)')
    const compact=window.matchMedia('(max-width: 1200px)')
    const update=()=>{setNarrow(rail.matches);setMedium(compact.matches);if(!mobile.matches)setMobileOpen(false)}
    rail.addEventListener('change',update);mobile.addEventListener('change',update);compact.addEventListener('change',update);update()
    return()=>{rail.removeEventListener('change',update);mobile.removeEventListener('change',update);compact.removeEventListener('change',update)}
  },[])
  const systemNavigationKeys = ["applications", "hostops", "network", "settings"]
  const visibleNavigation=navigation.filter(item=>!item.hidden)
  const pageTitle=visibleNavigation.find(item=>item.key===activePage)?.label
  const appModuleItems=visibleNavigation.filter(item=>String(item.key).startsWith('app-module-'))
  const appModuleChildren=appModuleItems.length?appModuleItems.map(item=>({...item,title:item.label})):[{key:'__app-modules-empty',label:'暂无业务模块',disabled:true}]
  const nav=(collapsed:boolean)=><nav aria-label="主导航"><Menu className="workspace-menu" mode="inline"
    inlineCollapsed={collapsed} selectedKeys={[activePage]}
    items={[{type:"group",label:collapsed?null:"工作空间",children:visibleNavigation.filter(item=>!systemNavigationKeys.includes(item.key)&&!String(item.key).startsWith('app-module-')).map(item=>({...item,title:item.label}))},{type:"group",label:collapsed?null:"业务模块",children:appModuleChildren},{type:"group",label:collapsed?null:"系统管理",children:visibleNavigation.filter(item=>systemNavigationKeys.includes(item.key)).map(item=>({...item,title:item.label}))}]}
    onClick={({key})=>{const item=visibleNavigation.find(page=>page.key===key);if(item){setMobileOpen(false);onNavigate(item.key)}}}/></nav>
  return <Layout className="workspace-shell">
    <Sider className="workspace-sider" theme="light" width={medium?198:222} collapsedWidth={66} collapsed={narrow} trigger={null}>
      <div className="workspace-brand" aria-label={appName}><span className="workspace-mark" aria-hidden="true">{brandMark}</span><span className="workspace-name">{appName}</span></div>
      {nav(narrow)}
    </Sider>
    <Layout className="workspace-body">
      <Header className="workspace-header">
        <Space size="small" className="workspace-breadcrumb">
          <Button className="workspace-mobile-toggle" type="text" icon={<MenuOutlined/>} aria-label="展开导航" aria-expanded={mobileOpen} onClick={()=>setMobileOpen(true)}/>
          <span className="workspace-breadcrumb-root">{appName} /</span><strong>{pageTitle}</strong>
        </Space>
        <Space size="small" wrap className="workspace-header-actions">
          <button type="button" ref={quickTrigger} className="foundation-quick-trigger" onClick={openSearch} aria-label="快速搜索" aria-keyshortcuts="Control+K Meta+K"><SearchOutlined/><span>快速搜索</span><kbd>⌘ K</kbd></button>
          {headerActions}
          <Dropdown trigger={['click']} placement="bottomRight" menu={{items:[
            {key:'identity',label:username,disabled:true},
            {key:'profile',label:'账户与安全',icon:<UserOutlined/>},
            {key:'settings',label:'系统设置',icon:<SettingOutlined/>},
            {key:'help',label:'使用帮助',icon:<QuestionCircleOutlined/>},
            {type:'divider'},
            {key:'logout',label:'退出登录',icon:<LogoutOutlined/>,danger:true,disabled:logoutDisabled},
          ],onClick:({key})=>{if(key==='settings')onSettings();if(key==='profile')onProfile();if(key==='help')onHelp();if(key==='logout'&&!logoutDisabled)onLogout()}}}>
            <Button className="workspace-profile" icon={<UserOutlined/>} aria-label="用户菜单" aria-haspopup="menu"/>
          </Dropdown>
        </Space>
      </Header>
      <Content><main className="workspace-content workspace-content-responsive" aria-label={pageTitle}>{children}</main></Content>
    </Layout>
    <Modal title="快速搜索" open={quickOpen} footer={null} width="min(460px,100vw)" onCancel={()=>setQuickOpen(false)} afterOpenChange={open=>{if(open)quickInput.current?.focus()}} destroyOnHidden><div className="foundation-quick-search"><Input ref={quickInput} autoFocus prefix={<SearchOutlined/>} aria-label="搜索页面或任务" placeholder="输入页面名称、任务编号或负责人" value={quickQuery} onChange={e=>setQuickQuery(e.target.value)} onPressEnter={()=>{if(searchResults.length===1)chooseSearch(searchResults[0])}}/><div className="foundation-quick-results">{searchStale&&quickQuery.trim()&&<small>任务同步尚未核实，结果仅来自当前缓存。</small>}{searchIncomplete&&quickQuery.trim()&&<small>历史任务按需分页；当前结果仅覆盖已加载记录。可先在开发任务页加载更多历史。</small>}{searchResults.length?searchResults.map(result=><button type="button" key={result.kind+':'+result.key} onClick={()=>chooseSearch(result)}><span><strong>{result.label}</strong><small>{result.kind==='task'?result.detail:'页面'}</small></span><RightOutlined/></button>):<Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有匹配的页面或任务"/>}</div></div></Modal>
    <Button className="foundation-help-float" icon={<QuestionCircleOutlined/>} aria-label="使用帮助" onClick={onHelp}/>
    <Drawer title={appName} placement="left" width={220} open={mobileOpen} onClose={()=>setMobileOpen(false)} destroyOnHidden>{nav(false)}</Drawer>
  </Layout>
}
