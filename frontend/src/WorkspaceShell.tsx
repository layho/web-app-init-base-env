import { useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { LogoutOutlined, MenuOutlined, SettingOutlined, UserOutlined, QuestionCircleOutlined } from '@ant-design/icons'
import { Button, Drawer, Dropdown, Layout, Menu, Space } from 'antd'
import './workspace.css'
const { Header, Sider, Content } = Layout
type NavigationItem<Key extends string> = {key:Key;label:string;icon:ReactNode}
type WorkspaceShellProps<Key extends string> = {
  appName:string;brandMark:string;username:string;activePage:Key;
  navigation:readonly NavigationItem<Key>[];onNavigate:(key:Key)=>void;
  onLogout:()=>void;onSettings:()=>void;onProfile:()=>void;onHelp:()=>void;logoutDisabled:boolean;headerActions?:ReactNode;children:ReactNode;
}
export function WorkspaceShell<Key extends string>({
  appName,brandMark,username,activePage,navigation,onNavigate,onLogout,onSettings,onProfile,onHelp,logoutDisabled,headerActions,children,
}:WorkspaceShellProps<Key>) {
  const [narrow,setNarrow]=useState(()=>typeof window!=='undefined'&&window.matchMedia('(max-width: 900px)').matches)
  const [medium,setMedium]=useState(()=>typeof window!=='undefined'&&window.matchMedia('(max-width: 1200px)').matches)
  const [mobileOpen,setMobileOpen]=useState(false)
  useEffect(()=>{
    const rail=window.matchMedia('(max-width: 900px)')
    const mobile=window.matchMedia('(max-width: 600px)')
    const compact=window.matchMedia('(max-width: 1200px)')
    const update=()=>{setNarrow(rail.matches);setMedium(compact.matches);if(!mobile.matches)setMobileOpen(false)}
    rail.addEventListener('change',update);mobile.addEventListener('change',update);compact.addEventListener('change',update);update()
    return()=>{rail.removeEventListener('change',update);mobile.removeEventListener('change',update);compact.removeEventListener('change',update)}
  },[])
  const pageTitle=navigation.find(item=>item.key===activePage)?.label
  const nav=(collapsed:boolean)=><nav aria-label="主导航"><Menu className="workspace-menu" mode="inline"
    inlineCollapsed={collapsed} selectedKeys={[activePage]}
    items={[{type:"group",label:collapsed?null:"工作空间",children:navigation.filter(item=>!["hostops","network","settings"].includes(item.key)).map(item=>({...item,title:item.label}))},{type:"group",label:collapsed?null:"系统管理",children:navigation.filter(item=>["hostops","network","settings"].includes(item.key)).map(item=>({...item,title:item.label}))}]}
    onClick={({key})=>{const item=navigation.find(page=>page.key===key);if(item){setMobileOpen(false);onNavigate(item.key)}}}/></nav>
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
    <Button className="foundation-help-float" icon={<QuestionCircleOutlined/>} aria-label="使用帮助" onClick={onHelp}/>
    <Drawer title={appName} placement="left" width={222} open={mobileOpen} onClose={()=>setMobileOpen(false)} destroyOnHidden>{nav(false)}</Drawer>
  </Layout>
}
