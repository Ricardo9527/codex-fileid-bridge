"""Windows menu bar equivalent, using the user's notification area."""
import json
import os
from pathlib import Path
from queue import SimpleQueue
import sys
import threading
import webbrowser

import psutil
from windows.service import Manager, serve

VERSION = '0.4.0'
REPO = 'https://github.com/Ricardo9527/codex-fileid-bridge'


def repair(status):
    number = status.get('incident') or '无'
    return (f'请根据 {REPO} 的 MAINTENANCE.md 排查 Windows 图片桥接，诊断编号 {number}，'
            f'版本 {VERSION}，配置 {status.get("route")}，服务 {status.get("service")}。'
            '先备份，保留缓存与个人网络配置，隔离验证通过后恢复服务。')


def icon_image():
    from PIL import Image, ImageDraw
    im = Image.new('RGBA',(128,128))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((2,2,125,125),28,fill='#147DED')
    d.arc((21,51,107,145),180,360,fill='white',width=10)
    for x in (33,95):
        d.line((x,41,x,94),fill='white',width=9)
    d.ellipse((55,23,73,41),fill='white')
    return im


class Panel:
    def __init__(self, root, manager):
        import tkinter as tk
        from tkinter import messagebox
        from PIL import ImageTk
        self.root, self.manager, self.tk, self.msg = root, manager, tk, messagebox
        self.queue = SimpleQueue()
        self.busy = self.details = False
        self.status = {}
        self.tray = None
        root.title('Codex Bridge')
        root.resizable(False,False)
        root.configure(bg='#F4F7FB')
        self.image = ImageTk.PhotoImage(icon_image())
        root.iconphoto(True,self.image)
        root.protocol('WM_DELETE_WINDOW',root.withdraw)
        self.frame=tk.Frame(root,bg='#F4F7FB',padx=18,pady=15)
        self.frame.pack(fill='both',expand=True)
        self.notice=''
        root.after(80,self.events)

    def events(self):
        while not self.queue.empty():
            self.queue.get()()
        self.root.after(80,self.events)

    def show(self):
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()
        self.details=False
        self.act()

    def act(self, name='status', quit_after=False):
        if self.busy:
            return
        self.busy=True
        self.draw()
        def work():
            try:
                data=self.manager.action(name)
                if name=='enable' and not data['error']:
                    data['error']='已开启。请完全退出 Codex 后重新打开。'
                if name=='restore' and not data['error']:
                    data['error']='已恢复原地址，图片缓存已保留。'
                    if quit_after:
                        self.queue.put(self.exit)
                        return
            except Exception:
                data=dict(self.status,error='操作未完成，请检查目录权限和服务状态。')
            def done():
                self.busy=False
                self.status=data
                self.notice=data.get('error','')
                self.draw()
            self.queue.put(done)
        threading.Thread(target=work,daemon=True).start()

    def confirm(self, enable, quit_after=False):
        detail=('Codex 的文字、图片和登录凭据会经过本机桥接。系统 HTTP/HTTPS 代理将用于新连接。'
                '开启后自动备份配置，并在登录时启动后台桥接。' if enable else
                '请先完全退出正在使用桥接的 Codex 和命令行会话，以免中断请求。恢复原地址后，服务将停止，图片缓存会保留。')
        if self.msg.askokcancel('启用图片桥接' if enable else '恢复原版 Codex',detail,parent=self.root):
            self.act('enable' if enable else 'restore',quit_after)

    def exit(self):
        if self.tray:
            self.tray.stop()
        self.root.destroy()

    def quit(self):
        if self.status.get('route')=='bridge' or self.status.get('service')=='running':
            result=self.msg.askyesnocancel('退出 Codex Bridge','同时关闭图片桥接并恢复原版 Codex 吗？\n选“否”仅退出管理器，后台桥接会继续运行。',parent=self.root)
            if result is None:
                return
            if result:
                self.confirm(False,True)
                return
        self.exit()

    def copy(self):
        self.root.clipboard_clear()
        self.root.clipboard_append(repair(self.status))
        self.notice='已复制，请在新的纯文字聊天中发给 Codex。'
        self.draw()

    def draw(self):
        t=self.tk
        for w in self.frame.winfo_children():
            w.destroy()
        def label(text,size=10,bold=False,color='#222B3A'):
            t.Label(self.frame,text=text,bg='#F4F7FB',fg=color,justify='left',anchor='w',
                    wraplength=340,font=('Microsoft YaHei UI',size,'bold' if bold else 'normal')).pack(fill='x',pady=3)
        def button(text,cmd,primary=False,disabled=False):
            t.Button(self.frame,text=text,command=cmd,relief='flat',bd=0,pady=6,padx=12,
                     font=('Microsoft YaHei UI',10),anchor='center' if primary else 'w',
                     state='disabled' if self.busy or disabled else 'normal',
                     bg='#146AE8' if primary else '#FFFFFF',fg='white' if primary else '#173455').pack(fill='x',pady=2)
        def flip():
            self.details=not self.details
            self.notice=''
            self.act()
        s=self.status
        enabled=s.get('route')=='bridge'
        running=s.get('service')=='running'
        blocked=s.get('route') in ('invalid','custom',None)
        label('诊断与修复' if self.details else 'Codex Bridge     v'+VERSION,14,True)
        state='运行正常' if running and enabled else '服务异常' if enabled else '已关闭'
        if blocked:
            state='请检查现有配置'
        if s.get('service')=='occupied':
            state='本地端口被其他程序占用'
        label('正在处理…' if self.busy else '●  '+state+'   ·   跟随系统代理',color='#16765A' if running and enabled else '#596575')
        if self.notice:
            label(self.notice,color='#925008')
        if self.details:
            label('服务    '+{'running':'运行中','stopped':'未运行','occupied':'端口占用'}.get(s.get('service'),'需检查'))
            label('配置    '+{'bridge':'本机桥接','default':'原始地址','custom':'其他服务'}.get(s.get('route'),'需检查'))
            label('缓存    '+('可读取' if 'valid' in s else '未建立或无法读取'))
            label('上传    '+{'network':'请检查网络和代理','protocol':'接口可能变化','reference':'图片引用失败'}.get(s.get('issue'),'暂无异常记录'))
            label('文字也发不出去时，先恢复原版并重开 Codex，再把修复指令发到新聊天。')
            button('复制修复指令',self.copy,True)
            if enabled and not running:
                button('重新启动服务',lambda:self.act('enable'))
            button('恢复原版 Codex',lambda:self.confirm(False),disabled=not (enabled or running))
            button('‹  返回',flip)
        else:
            button('关闭图片桥接' if enabled else '开启图片桥接',lambda:self.confirm(not enabled),True,blocked)
            label('累计减少的请求体积')
            amount=s.get('reduction',0)
            label(f'{amount/1e9:.2f} GB' if amount>=1e9 else f'{amount/1e6:.2f} MB',18,True)
            rate=f"{100*s['hits']/s['images']:.1f}%" if s.get('images') else '—'
            label(f"有效缓存  {s.get('valid','—')} 张       命中率  {rate}")
            button('诊断与修复                                      ›',flip)
            button(('✓  ' if s.get('login') else '○  ')+'登录时启动管理器',lambda:self.act('login-off' if s.get('login') else 'login-on'))
            button('检查更新   ↗',lambda:webbrowser.open(REPO+'/releases/latest'))
            button('GitHub   ↗',lambda:webbrowser.open(REPO))
            button('退出',self.quit)
        self.root.update_idletasks()
        w=max(self.frame.winfo_reqwidth(),365)
        h=self.frame.winfo_reqheight()
        self.root.geometry(f'{w}x{h}+{max(0,self.root.winfo_screenwidth()-w-22)}+{max(0,self.root.winfo_screenheight()-h-80)}')


def main():
    if sys.argv[1:2]==['serve']:
        serve()
        return
    import tkinter as tk
    import pystray
    import ctypes
    ctypes.windll.user32.SetProcessDPIAware()
    root=tk.Tk()
    root.withdraw()
    panel=Panel(root, Manager(Path.home()))
    if '--test-ui' in sys.argv:
        panel.draw()
        panel.details=True
        panel.draw()
        root.update()
        root.destroy()
        return
    def open_panel(icon,item):
        panel.queue.put(panel.show)
    def exit_panel(icon,item):
        def ask():
            root.deiconify()
            panel.quit()
        panel.queue.put(ask)
    panel.tray=pystray.Icon('CodexBridge',icon_image(),'Codex Bridge',pystray.Menu(
        pystray.MenuItem('打开 Codex Bridge',open_panel,default=True),pystray.MenuItem('退出',exit_panel)))
    panel.tray.run_detached()
    if '--login' not in sys.argv:
        panel.show()
    else:
        panel.act()
    root.mainloop()


if __name__=='__main__':
    main()
