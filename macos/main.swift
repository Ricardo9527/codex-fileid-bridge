import AppKit
import SwiftUI

let repo = "https://github.com/Ricardo9527/codex-fileid-bridge"
let accent = Color(red: 0.04, green: 0.49, blue: 0.95)

struct Snapshot: Decodable {
    var service: String, route: String, agent: Bool, login: Bool
    var valid: Int?, hits: Int?, images: Int?, reduction: Int?
    var issue: String?, incident: String?, error: String?
    var enabled: Bool { route == "bridge" }
    var good: Bool { enabled && service == "running" }
    var warning: Bool { (enabled && !good) || route == "invalid" || service == "occupied" || issue?.isEmpty == false }
    var status: String {
        if route == "invalid" { return "无法解析配置" }
        if route == "custom" { return "使用自定义地址" }
        if service == "occupied" { return "端口被占用" }
        if good { return "桥接运行正常" }
        if enabled { return "桥接服务异常" }
        return service == "running" ? "已恢复原地址 · 服务仍在运行" : "正在使用原始地址"
    }
    var repair: String {
        let id = (incident ?? "").isEmpty ? "" : "，诊断编号 " + (incident ?? "")
        return "请根据 \(repo) 的 MAINTENANCE.md 排查并修复 Mac 上的 Codex 图片桥接（服务 \(service)，配置 \(route)，最近的图片问题 \(issue?.isEmpty == false ? issue! : "未记录")\(id)）。先核对当前安装与日志，保留图片缓存和个人网络配置，备份后隔离验证，修复成功后恢复服务。"
    }
}

final class Model: ObservableObject {
    @Published var data: Snapshot?
    @Published var busy = false
    @Published var details = false
    @Published var notice = ""
    @Published var copied = false
    @Published var checking = false
    func checkUpdate() {
        guard !checking else {return}
        checking = true
        var request = URLRequest(url:URL(string:"https://api.github.com/repos/Ricardo9527/codex-fileid-bridge/releases/latest")!)
        request.setValue("Codex-Bridge-Mac",forHTTPHeaderField:"User-Agent")
        URLSession.shared.dataTask(with:request) { data,response,_ in
            struct Release:Decodable { let tag_name:String }
            let version=data.flatMap { try? JSONDecoder().decode(Release.self,from:$0).tag_name }
            DispatchQueue.main.async {
                self.checking = false
                if let tag=version, tag.range(of:"^v[0-9.]+$",options:.regularExpression) != nil {
                    self.notice = tag == "v0.4.0" ? "已是最新版本 v0.4.0" : "最新发布为 "+tag+"，请在 GitHub 查看。"
                } else {
                    self.notice = "无法读取发布信息，可前往 GitHub 查看 Releases。"
                }
            }
        }.resume()
    }
    @Published var pending = false
    var quitLater = false
    var owner: AppDelegate!
    var clientOpen: Bool {
        !NSRunningApplication.runningApplications(withBundleIdentifier: "com.openai.codex").isEmpty
    }
    func copy() {
        let text = data?.repair ?? "请根据 \(repo) 的 MAINTENANCE.md 修复 Codex 图片桥接及 Mac 管理器。先备份，保留缓存和代理，隔离验证后恢复服务。"
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
        copied = true
        DispatchQueue.main.asyncAfter(deadline: .now()+2) { self.copied = false }
    }
    func link(_ path: String = "") { NSWorkspace.shared.open(URL(string: repo + path)!) }
    func run(_ action: String = "status") {
        if busy { return }
        busy = true
        if action != "status" { notice = "" }
        let helper = Bundle.main.bundleURL.appendingPathComponent("Contents/MacOS/BridgeHelper")
        DispatchQueue.global(qos: .userInitiated).async {
            let p = Process(), pipe = Pipe()
            p.executableURL = helper
            p.arguments = [action]
            p.standardOutput = pipe
            p.standardError = FileHandle.nullDevice
            var result: Snapshot?
            do {
                try p.run()
                let raw = pipe.fileHandleForReading.readDataToEndOfFile()
                p.waitUntilExit()
                result = try JSONDecoder().decode(Snapshot.self,from:raw)
            } catch {}
            let answer = result
            DispatchQueue.main.async { self.complete(action,answer) }
        }
    }
    func complete(_ action: String,_ result: Snapshot?) {
        busy = false
        data = result
        owner.updateIcon()
        guard let r = result else {
            notice = "管理助手不可用。打开配置，移除指向 127.0.0.1:18766 的 openai_base_url 行，再重开 Codex。"
            details = true
            quitLater = false
            return
        }
        if let error = r.error, !error.isEmpty {
            notice = error
            details = true
            quitLater = false
            return
        }
        if action == "enable" {
            pending = false
            quitLater = false
            notice = "服务已就绪。请重新打开 Codex 让配置生效。"
        } else if action == "defer" {
            pending = true
            notice = ""
        } else if action == "restore" || action == "finish" {
            pending = false
            notice = "已恢复原地址，缓存已保留。"
            if quitLater { owner.exitNow(); return }
        }
        if pending && !clientOpen { run("finish") }
    }
    func enable() {
        let a = NSAlert()
        a.messageText = "启用本地图片桥接？"
        a.informativeText = "Codex 模型请求、代码、图片和登录凭据将经过这台 Mac 上的桥接。服务跟随系统 HTTP/HTTPS 代理连接 ChatGPT，使用你的账号上传图片。配置自动备份，后台服务会随登录启动。切换代理端口后，新连接会自动跟随。"
        a.addButton(withTitle:"启用")
        a.addButton(withTitle:"取消")
        owner.panel.performClose(nil)
        let choice = a.runModal()
        owner.show(refresh:false)
        if choice == .alertFirstButtonReturn { run("enable") }
    }
    func restore(_ quit: Bool = false) {
        if busy { return }
        if quit && data?.enabled == false && data?.service != "running" {
            owner.exitNow(); return
        }
        let a = NSAlert()
        a.messageText = quit ? "恢复原地址并退出？" : "恢复原版 Codex？"
        a.informativeText = "只移除本机桥接地址，保留图片缓存、代理和其他设置。请结束正在使用桥接的命令行会话。" + (clientOpen ? "桌面端退出后再停止服务，请用 ⌘Q 完全退出 Codex 后重新打开。" : "")
        a.addButton(withTitle: quit ? "恢复并退出" : "恢复原版")
        a.addButton(withTitle:"取消")
        if quit { a.addButton(withTitle:"仅退出管理器") }
        owner.panel.performClose(nil)
        NSApp.activate(ignoringOtherApps:true)
        let choice = a.runModal()
        if choice == .alertThirdButtonReturn { owner.exitNow(); return }
        owner.show(refresh:false)
        if choice != .alertFirstButtonReturn { return }
        quitLater = quit
        run(clientOpen ? "defer" : "restore")
    }
}

struct Panel: View {
    @ObservedObject var m: Model
    var s: Snapshot? { m.data }
    var buttonTint: Color { s?.warning == true ? .orange : s?.good == true ? .green : .secondary }
    func item(_ symbol:String,_ name:String,_ tail:String="chevron.right",_ action:@escaping ()->Void) -> some View {
        Button(action: action) {
            HStack(spacing:10) {
                Image(systemName:symbol).foregroundStyle(.secondary).frame(width:18)
                Text(name)
                Spacer()
                if !tail.isEmpty { Image(systemName:tail).font(.system(size:11,weight:.medium)).foregroundStyle(.tertiary) }
            }.frame(height:31).contentShape(Rectangle())
        }.buttonStyle(.plain)
    }
    func check(_ title:String,_ value:String,_ ok:Bool) -> some View {
        HStack(spacing:8) {
            Image(systemName:ok ? "checkmark.circle.fill":"exclamationmark.circle.fill")
                .foregroundStyle(ok ? Color.green : Color.orange)
            Text(title)
            Spacer()
            Text(value).foregroundStyle(.secondary)
        }.frame(height:26)
    }
    var intro: String {
        guard let s else { return "在新的纯文字聊天中发送修复指令。" }
        if m.pending { return "请完全退出 Codex，管理器将自动停止桥接。重新打开后会使用原地址。" }
        if s.service == "occupied" { return "18766 端口由其他进程占用。请先恢复原版，再检查占用。管理器不会结束其他进程。" }
        if s.route == "invalid" || s.route == "custom" { return "配置不可识别或使用自定义地址。请先检查配置，管理器会保留原文件。" }
        if !s.agent && !s.enabled { return "开启后自动创建本机后台服务。请先将应用移到应用程序文件夹。" }
        if s.enabled && !s.good { return "先尝试重新启动服务。仍无法连接时，恢复原版并重开 Codex，发送修复指令。" }
        if s.issue == "protocol" { return "最近的图片请求疑似遇到协议变化。请复制修复指令，在新聊天中发送给 Codex。" }
        if s.issue == "network" { return "最近上传连接失败。请先检查网络与代理节点，再重试上传。" }
        if s.issue == "reference" { return "最近的图片引用检查失败。请在新聊天里发送修复指令，保留原缓存。" }
        return "遇到问题时，复制指令到新的纯文字聊天。若连文字也发不出，先恢复原版并重开 Codex。"
    }
    @ViewBuilder var home: some View {
        HStack(spacing:11) {
            Image(systemName:"photo.stack.fill").font(.system(size:19)).foregroundStyle(.white)
                .frame(width:40,height:40).background(accent.gradient,in:RoundedRectangle(cornerRadius:11))
            VStack(alignment:.leading,spacing:4) {
                Text("图片桥接").font(.system(size:15,weight:.semibold))
                HStack(spacing:5) {
                    Circle().fill(buttonTint).frame(width:7,height:7)
                    Text(m.pending ? "等待 Codex 退出" : s?.status ?? "正在读取状态").font(.system(size:12)).foregroundStyle(.secondary)
                }
            }
            Spacer()
            Toggle("图片桥接",isOn:Binding(get:{s?.enabled ?? false},set:{ if $0 { m.enable() } else { m.restore() } }))
                .toggleStyle(.switch).labelsHidden().disabled(m.busy || s == nil || s?.route == "custom" || s?.route == "invalid")
        }.padding(.vertical,5)
        VStack(alignment:.leading,spacing:9) {
            Text("累计减少的请求体积").font(.system(size:12,weight:.medium)).foregroundStyle(.secondary)
            HStack(alignment:.firstTextBaseline,spacing:6) {
                let bytes = Double(s?.reduction ?? 0)
                let gb = bytes >= 1e9
                Text(s?.reduction == nil ? "—" : String(format:"%.2f",bytes / (gb ? 1e9 : 1e6)))
                    .font(.system(size:31,weight:.semibold,design:.rounded)).monospacedDigit()
                Text(gb ? "GB":"MB").font(.headline).foregroundStyle(.secondary)
                Spacer()
                Image(systemName:"arrow.down.right.and.arrow.up.left").font(.title2).foregroundStyle(accent)
            }
            Divider()
            HStack {
                Text("有效缓存").foregroundStyle(.secondary)
                Text(s?.valid.map { $0.formatted()+" 张" } ?? "—").bold()
                Spacer()
                Text("命中率").foregroundStyle(.secondary)
                Text((s?.images ?? 0) > 0 ? String(format:"%.1f%%",100*Double(s?.hits ?? 0)/Double(s!.images!)) : "—").bold()
            }.font(.system(size:12)).monospacedDigit()
        }.padding(14).background(accent.opacity(0.075),in:RoundedRectangle(cornerRadius:14))
        .help("按现存日志累计模型请求改写前后的字节差，不包含独立上传、压缩和重试产生的实际流量。有效缓存按到期时间估算。")
        VStack(spacing:0) {
            item("stethoscope","诊断与修复",s?.warning == true ? "exclamationmark.circle.fill":"chevron.right") {
                m.details = true; m.run()
            }
            HStack(spacing:10) {
                Image(systemName:"power").foregroundStyle(.secondary).frame(width:18)
                Text("登录时启动管理器")
                Spacer()
                Toggle("登录时启动管理器",isOn:Binding(get:{s?.login ?? false},set:{m.run($0 ? "login-on":"login-off")}))
                    .labelsHidden().toggleStyle(.switch).controlSize(.small).disabled(m.busy || s == nil)
            }.frame(height:31)
            item("arrow.triangle.2.circlepath",m.checking ? "正在检查…" : "检查桥接更新",""){m.checkUpdate()}
            item("chevron.left.forwardslash.chevron.right","GitHub","arrow.up.right"){m.link()}
            Divider().padding(.vertical,5)
            item("rectangle.portrait.and.arrow.right","退出",""){m.restore(true)}.disabled(m.busy)
        }
    }
    @ViewBuilder var diagnostic: some View {
        VStack(spacing:3) {
            if let s {
                check("桥接服务",s.service == "running" ? "运行中":s.service == "occupied" ? "端口占用":s.service == "stopped" ? "未运行":"检查异常",s.service == "running" || (!s.enabled && s.service == "stopped"))
                check("Codex 配置",s.enabled ? "本机桥接":s.route == "default" ? "原始地址":"需检查",s.enabled || s.route == "default")
                check("图片缓存",s.valid == nil ? (s.enabled ? "无法读取":"尚未建立"):"可读取",s.valid != nil || !s.enabled)
                check("最近图片异常",s.issue == "protocol" ? "协议异常":s.issue == "network" ? "连接失败":s.issue == "reference" ? "引用失败":s.issue == nil ? "无日志":"未发现",s.issue?.isEmpty ?? !s.enabled)
            }
        }
        Divider()
        Text(intro).font(.system(size:13)).lineSpacing(3).fixedSize(horizontal:false,vertical:true)
        if let id=s?.incident, !id.isEmpty { Text("诊断编号  "+id).font(.caption.monospaced()).textSelection(.enabled) }
        if s?.enabled == false && s?.service == "running" && !m.pending && s?.route == "default" {
            Button("停止后台桥接"){m.restore()}.disabled(m.busy)
        }
        if s?.enabled == true && s?.good == false && s?.service != "occupied" {
            Button("重新启动服务"){m.run("enable")}.disabled(m.busy)
        }
        Button(action:m.copy) {
            Label(m.copied ? "已复制":"复制修复指令",systemImage:m.copied ? "checkmark":"doc.on.doc").frame(maxWidth:.infinity)
        }.buttonStyle(.borderedProminent).controlSize(.large)
        Button(action:{ m.restore() }) { Text("恢复原版 Codex").frame(maxWidth:.infinity) }
            .controlSize(.large).disabled(m.busy || s?.enabled != true)
        item("folder","在 Finder 中查看配置","arrow.up.right") {
            NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath:NSHomeDirectory()+"/.codex/config.toml")])
        }
        Text("仅查看本机状态与日志，不会发送测试消息。").font(.caption).foregroundStyle(.secondary)
    }
    var body: some View {
        VStack(alignment:.leading,spacing:12) {
            HStack {
                if m.details {
                    Button(action:{m.details=false}) {Image(systemName:"chevron.left")}.buttonStyle(.plain)
                    Text("诊断与修复").font(.headline)
                } else {
                    Text("Codex Bridge").font(.system(size:16,weight:.bold))
                    Text("v0.4.0").font(.caption).foregroundStyle(.secondary)
                }
                Spacer()
                if m.busy { ProgressView().controlSize(.small) }
                else { Button(action:{m.notice="";m.run()}) { Image(systemName:"arrow.clockwise") }.buttonStyle(.plain).help("刷新本机状态") }
            }
            if !m.notice.isEmpty || (m.pending && !m.details) {
                Text(m.pending ? "配置已恢复。请用 ⌘Q 退出 Codex，桥接会随后停止。" : m.notice)
                    .font(.caption).fixedSize(horizontal:false,vertical:true).foregroundStyle(.secondary)
            }
            if m.details { diagnostic } else { home }
        }.padding(18).frame(width:340).fixedSize(horizontal:false,vertical:true).tint(accent)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate {
    let panel = NSPopover()
    let model = Model()
    var item: NSStatusItem!
    var ending = false
    func applicationDidFinishLaunching(_ notification: Notification) {
        model.owner = self
        item = NSStatusBar.system.statusItem(withLength:NSStatusItem.squareLength)
        updateIcon()
        item.button?.target = self
        item.button?.action = #selector(toggle)
        panel.behavior = .transient
        panel.animates = false
        panel.contentViewController = NSHostingController(rootView: Panel(m:model))
        NSWorkspace.shared.notificationCenter.addObserver(self,selector:#selector(closed(_:)),name:NSWorkspace.didTerminateApplicationNotification,object:nil)
        if CommandLine.arguments.contains("--login") { model.run() } else { DispatchQueue.main.asyncAfter(deadline:.now()+0.25) { self.show() } }
    }
    func updateIcon() {
        let image=NSImage(systemSymbolName:model.data?.warning == true ? "exclamationmark.triangle" : model.data?.good == true ? "photo.stack.fill":"photo.stack",accessibilityDescription:"Codex Bridge")
        image?.isTemplate=true
        item.button?.image=image
        item.button?.toolTip="Codex Bridge · "+(model.data?.status ?? "检查中")
    }
    @objc func closed(_ n: Notification) {
        guard let app=n.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication, app.bundleIdentifier=="com.openai.codex" else {return}
        DispatchQueue.main.asyncAfter(deadline:.now()+0.25) {
            if self.model.pending && !self.model.clientOpen { self.model.run("finish") }
            else if self.model.data?.good == true { self.model.notice="" }
        }
    }
    func show(refresh:Bool = true) {
        guard let b=item.button else {return}
        if refresh { model.details=false; model.run() }
        if let view=panel.contentViewController?.view {
            view.setFrameSize(view.fittingSize)
            panel.contentSize = view.fittingSize
        }
        NSApp.activate(ignoringOtherApps:true)
        panel.show(relativeTo:b.bounds,of:b,preferredEdge:.minY)
        panel.contentViewController?.view.window?.makeKey()
    }
    @objc func toggle() { if panel.isShown { panel.performClose(nil) } else { show() } }
    func applicationShouldHandleReopen(_ sender:NSApplication,hasVisibleWindows flag:Bool)->Bool {show();return true}
    func exitNow() { ending=true;NSApp.terminate(nil) }
    func applicationShouldTerminate(_ sender:NSApplication) -> NSApplication.TerminateReply {
        if ending {return .terminateNow}
        DispatchQueue.main.async { self.model.restore(true) }
        return .terminateCancel
    }
}
let app=NSApplication.shared
let delegate=AppDelegate()
app.setActivationPolicy(.accessory)
app.delegate=delegate
app.run()
