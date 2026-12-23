"""Optional browser acceptance. Run with Playwright Python and Chrome."""
import os
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from playwright.sync_api import sync_playwright
from install import install


def check(root):
    app = install(root/"独立 安装").parent
    fake=root/"模拟 工具"
    fake.mkdir()
    marker=root/"unexpected"
    (fake/"codex.cmd").write_text(f'echo BAD > "{marker}"')
    env=dict(os.environ,SYNAPSE_AGENT_DIRS=str(fake))
    expected=json.loads(subprocess.check_output([sys.executable,"-B","-E","-S","-X","utf8",app/"discovery.py"],cwd=root,env=env))
    proc = subprocess.Popen([sys.executable,"-B","-E","-S","-X","utf8",app/"studio.py",
                             "--home",root/"本地 用户","--headless"],stdout=subprocess.PIPE,text=True,cwd=root,env=env)
    try:
        url = proc.stdout.readline().strip()
        try:
            urlopen(Request(url.split('#')[0]+"api",data=b"{}"))
            raise AssertionError("unauthenticated access")
        except HTTPError as e:
            assert e.code == 403
        try:
            urlopen(Request(url.split('#')[0]+"api/events"))
            raise AssertionError("unauthenticated sse access")
        except HTTPError as e:
            assert e.code == 403
        with sync_playwright() as pw:
            exe = os.environ.get("SYNAPSE_CHROME_EXE")
            browser = pw.chromium.launch(executable_path=exe, headless=True) if exe else pw.chromium.launch(channel="chrome", headless=True)
            p=browser.new_page(viewport={"width":1366,"height":850})
            p.set_default_timeout(3500)
            errors=[]
            p.on("pageerror",lambda exc:errors.append(str(exc)))
            p.on("dialog",lambda d:d.accept())
            def click(text):
                p.get_by_role("button",name=text,exact=True).last.click()
            def fill(name,value):
                p.locator("dialog [name="+name+"]").fill(value)
            def wait(text):
                p.get_by_text(text,exact=True).first.wait_for()
            def submit():
                with p.expect_response("**/api") as response:
                    p.locator("dialog form button.primary").click()
                body=response.value.json()
                assert not body.get("error"),body.get("error")
                return body
            def layout():
                assert p.evaluate("document.documentElement.scrollWidth<=innerWidth && document.querySelector('nav').scrollWidth<=document.querySelector('nav').clientWidth")
            p.goto(url)
            wait("欢迎使用协同工坊")
            layout()
            if len(sys.argv)>1:
                p.screenshot(path=str(Path(sys.argv[1])/"welcome.png"))
            with p.expect_response("**/api") as info:
                click("环境检测")
            assert info.value.json()=={"report":expected}
            wait("环境与 Agent 发现")
            assert not p.locator("[data-op=choose]").count()
            click("关闭")
            click("体验模式")
            wait("Agent 团队")
            layout()
            if len(sys.argv)>1:
                p.screenshot(path=str(Path(sys.argv[1])/"preview.png"))
            p.set_viewport_size({"width":375,"height":812})
            for name in ["工作概览","任务中心","Agent 管理","协作记录","工作站管理","备份与迁移"]:
                click(name)
                assert p.inner_text("h1")==name
                layout()
                if name=="工作概览" and len(sys.argv)>1:
                    p.screenshot(path=str(Path(sys.argv[1])/"mobile.png"),full_page=True)
            click("Agent 管理")
            click("环境检测")
            wait("环境与 Agent 发现")
            assert p.locator("dialog").evaluate("el=>el.scrollWidth<=el.clientWidth")
            click("重新检测")
            p.locator('[data-op=choose][data-value=Codex]').click()
            click("关闭")
            assert not p.locator("main").get_by_text("Codex",exact=True).count()
            p.set_viewport_size({"width":1366,"height":850})
            click("环境检测")
            wait("环境与 Agent 发现")
            if len(sys.argv)>1:
                p.screenshot(path=str(Path(sys.argv[1])/"scan.png"))
            p.locator('[data-op=choose][data-value=Codex]').click()
            added=submit()
            assert added["agents"][-1]["adapter"]=="manual"
            wait("Codex")
            assert not marker.exists()
            click("工作站管理")
            click("新建工作站")
            a=submit()
            wait("Agent 团队")
            click("＋ 新建任务")
            fill("project","验收")
            fill("title","独立任务")
            i=submit()["selected"]
            click("授权此任务")
            click("开始派发")
            click("保存断点")
            fill("done","完成接口")
            fill("progress","60")
            fill("next_step","复核")
            submit()
            click("交接协调者")
            fill("reason","交接测试")
            t=submit()["tasks"][0]
            assert (t["id"],t["coordinator"],t["progress"])==(i,"B",60)
            click("授权此任务")
            click("开始派发")
            click("提交验收")
            fill("done","复核完成")
            submit()
            click("人工确认完成")
            p.locator("dialog .merged").wait_for()
            click("关闭")
            click("Agent 管理")
            click("＋ 添加成员")
            fill("name","新成员")
            fill("roles","审核，开发")
            submit()
            wait("新成员")
            click("编辑")
            p.select_option("dialog [name=state]","paused")
            submit()
            wait("已暂停")
            click("备份与迁移")
            click("导出配置")
            p.locator("dialog pre").wait_for()
            exported=p.inner_text("dialog pre")
            assert Path(exported).is_file()
            click("关闭")
            click("创建备份")
            p.locator("dialog pre").wait_for()
            backup=p.inner_text("dialog pre")
            click("关闭")
            click("恢复备份")
            fill("path",str(root/"恢复"))
            fill("source",backup)
            b=submit()
            assert b["tasks"][0]["id"]==i and a["identity"]!=b["identity"]
            wait("Agent 团队")
            click("切换工作站")
            click("新建工作站")
            fill("path",str(root/"新站"))
            p.select_option("dialog [name=profile]","import")
            fill("source",exported)
            c=submit()
            assert not c["tasks"] and len(c["agents"])==3
            wait("Agent 团队")
            click("切换工作站")
            click("打开")
            p.locator(".task",has_text="独立任务").wait_for()
            click("任务中心")
            p.fill("#search","无此项")
            wait("暂无匹配任务")
            p.reload()
            p.locator(".task",has_text="独立任务").wait_for()
            click("Agent 管理")
            click("＋ 添加成员")
            fill("name","offline")
            p.select_option("dialog [name=adapter]","cli")
            submit()
            wait("offline")
            click("任务中心")
            click("＋ 新建任务")
            fill("project","test")
            fill("title","失败测试")
            p.select_option("dialog [name=actor]","offline")
            submit()
            click("授权此任务")
            click("开始派发")
            p.locator("dialog .paused").wait_for()
            assert "CLI" in p.inner_text("dialog .error")
            assert "授权此任务" in p.inner_text("dialog")
            click("关闭")
            click("Agent 管理")
            click("＋ 添加成员")
            fill("name","文件员")
            p.select_option("dialog [name=adapter]","file")
            submit()
            wait("文件员")
            click("任务中心")
            click("＋ 新建任务")
            fill("project","P62")
            fill("title","回收测试")
            p.select_option("dialog [name=actor]","文件员")
            collect_id=submit()["selected"]
            with p.expect_response("**/api"):
                click("授权此任务")
            with p.expect_response("**/api") as disp_resp:
                click("开始派发")
            disp_receipt=disp_resp.value.json()["receipt"]
            Path(disp_receipt["result_path"]).write_text(
                json.dumps({"task_id":collect_id,"dispatch_id":disp_receipt["dispatch_id"],"outcome":"deliver","done":"文件回收通过"},ensure_ascii=False),
                encoding="utf8")
            click("回收结果")
            collected=submit()
            assert collected["receipt"]["outcome"]=="deliver"
            p.locator("dialog .awaiting_user").wait_for()
            assert "文件回收通过" in p.inner_text("dialog")
            # v0.4.0: Normal task must NOT render an empty SVG DAG container
            assert p.locator("dialog .dag-svg").count() == 0
            click("关闭")
            # v0.4.0: Diamond SVG DAG topology rendering, click-highlight & XSS safety
            p.locator("button", has_text="＋ 新建任务").last.click()
            fill("project","DAG")
            fill("title","拓扑验证")
            p.select_option("dialog [name=actor]","A")
            dag_parent_id=submit()["selected"]
            dag_plan={
                "summary":"diamond test",
                "max_concurrent":2,
                "subtasks":[
                    {"key":"root","title":"<img src=x onerror=window.__xss=1>根任务","assignee":"A","depends_on":[]},
                    {"key":"left","title":"左分支","assignee":"B","depends_on":["root"]},
                    {"key":"right","title":"右分支","assignee":"A","depends_on":["root"]},
                    {"key":"join","title":"汇合收口","assignee":"B","depends_on":["left","right"]},
                ],
            }
            set_res=p.evaluate("""async ([tid, plan]) => {
                const res = await fetch('/api', {
                    method: 'POST',
                    headers: {'X-Session': location.hash.slice(1)},
                    body: JSON.stringify({action:'set_plan', id: tid, plan, version: s.version}),
                });
                return await res.json();
            }""", [dag_parent_id, dag_plan])
            assert set_res.get("tasks"), set_res
            p.reload()
            click("任务中心")
            p.locator(".task",has_text="拓扑验证").first.click()
            p.locator("dialog .dag-svg").wait_for()
            assert p.locator("dialog .dag-node").count() == 4
            assert p.locator("dialog .dag-edge").count() == 4
            assert p.evaluate("() => !window.__xss")
            p.locator('dialog .dag-node[data-key="root"]').click()
            assert p.locator("dialog .dag-edge.is-active").count() == 2
            assert p.locator('dialog .dag-node[data-key="root"].is-active').count() == 1
            click("关闭")
            # v0.5.0: Pending-approval badge filter, notify toggle, and SSE live push refresh
            p.locator('[data-op="toggle_attention"]').click()
            assert p.locator(".task", has_text="回收测试").count() == 1
            assert p.locator(".task", has_text="拓扑验证").count() == 0
            p.locator('[data-op="toggle_attention"]').first.click()
            p.locator('[data-op="toggle_notify"]').click()
            assert "提醒:开" in p.locator('[data-op="toggle_notify"]').inner_text()
            p.locator('[data-op="toggle_notify"]').click()
            assert "提醒:关" in p.locator('[data-op="toggle_notify"]').inner_text()
            sse_title = "SSE实时推送验证"
            push_res = p.evaluate("""async (title) => {
                const res = await fetch('/api', {
                    method: 'POST',
                    headers: {'X-Session': location.hash.slice(1)},
                    body: JSON.stringify({action:'submit', actor:'A', project:'SSE', title, version: s.version}),
                });
                return await res.json();
            }""", sse_title)
            assert push_res.get("selected"), push_res
            p.locator(".task", has_text=sse_title).first.wait_for(timeout=3500)
            # v0.6.0: Apply reusable workflow template -> draft DAG rendered, awaits human approval
            p.locator(".task", has_text=sse_title).first.click()
            click("套用协同模板")
            p.select_option("dialog [name=template]", "parallel-audit")
            p.locator('dialog [name="role_security"]').wait_for()
            wf_res = submit()
            wf_task = next(t for t in wf_res["tasks"] if t["id"] == push_res["selected"])
            assert wf_task["plan_status"] == "draft", wf_task
            assert len(wf_task["plan"]["subtasks"]) == 3
            p.locator("dialog .dag-svg").wait_for()
            assert p.locator("dialog .dag-node").count() == 3
            assert p.locator("dialog .dag-edge").count() == 2
            p.get_by_role("button", name="批准计划并自动派工", exact=True).wait_for()
            click("关闭")
            # v0.7.0: Health self-check & Markdown audit export in 备份与迁移
            click("备份与迁移")
            click("健康与备份自检")
            wait("工作站健康与备份自检")
            assert "SQLite 完整性" in p.locator("dialog").inner_text()
            click("关闭")
            click("导出审计报告 (MD)")
            wait("操作完成")
            assert ".md" in p.locator("dialog pre").inner_text()
            click("关闭")
            assert not errors,errors
            click("退出工坊")
            wait("协同工坊已退出")
            browser.close()
            assert proc.wait(timeout=5)==0
            print("Browser acceptance PASS")
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait()


if __name__=="__main__":
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp))
