import tkinter as tk
from tkinter import ttk, scrolledtext, messagebox
import ttkbootstrap as tb
from ttkbootstrap.constants import *
import threading
import time
import queue
import sqlite3
import os
import requests
import random
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

# ================= 配置区域 =================
DB_PATH = os.path.join(os.path.dirname(__file__), "gallica_corpus_data.db")
AUTH_STATE_PATH = os.path.join(os.path.dirname(__file__), "playwright_state.json")
SRU_URL = "https://gallica.bnf.fr/SRU"

# 高质量检索策略:
# 之前是 gallica all "Chine" (只要正文提到哪怕一次中国都会被抓，导致有11万本且很多是水文)
# 现在改为: dc.title any "Chine Chinois Pékin Canton" OR dc.subject any "Chine"
BASE_CQL_QUERY = '(dc.title any "Chine Chinois Pékin Canton" or dc.subject any "Chine") and dc.language all "fre" and dc.type all "monographie"'

# 为了绕过 Gallica API 的深度分页限制 (500 Error, 约3000条上限)，我们按年份区间进行拆分检索
YEAR_RANGES = [
    " and dc.date <= 1850",
    " and dc.date > 1850 and dc.date <= 1880",
    " and dc.date > 1880 and dc.date <= 1900",
    " and dc.date > 1900 and dc.date <= 1910",
    " and dc.date > 1910 and dc.date <= 1920",
    " and dc.date > 1920 and dc.date <= 1930",
    " and dc.date > 1930 and dc.date <= 1940",
    " and dc.date > 1940"
]

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.2 Safari/605.1.15"
]

def init_db():
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS books (
            ark_id TEXT PRIMARY KEY,
            title TEXT,
            author TEXT,
            publish_year TEXT,
            publisher TEXT,
            language TEXT,
            doc_type TEXT,
            gallica_url TEXT,
            text_content TEXT,
            text_status TEXT DEFAULT 'pending'
        )
    ''')
    conn.commit()
    return conn

# ================= 元数据抓取线程 =================
class MetadataCrawlerThread(threading.Thread):
    def __init__(self, log_queue, progress_queue, target_records, max_retries):
        super().__init__()
        self.log_queue = log_queue
        self.progress_queue = progress_queue
        self.target_records = target_records
        self.max_retries = max_retries
        self.is_running = True
        self.daemon = True

    def log(self, message):
        self.log_queue.put(message)

    def update_progress(self, phase, current, total, eta_str=""):
        self.progress_queue.put({"phase": phase, "current": current, "total": total, "eta": eta_str})

    def run(self):
        try:
            self.log("🚀 初始化数据库...")
            conn = init_db()
            cursor = conn.cursor()
            
            with sync_playwright() as p:
                self.log("🦊 启动 Firefox 浏览器用于元数据抓取 (突破反爬限制)...")
                browser = p.firefox.launch(headless=False)
                
                # 如果有保存的凭证，加载它
                if os.path.exists(AUTH_STATE_PATH):
                    context = browser.new_context(
                        storage_state=AUTH_STATE_PATH,
                        user_agent=random.choice(USER_AGENTS),
                        ignore_https_errors=True
                    )
                else:
                    context = browser.new_context(
                        user_agent=random.choice(USER_AGENTS),
                        ignore_https_errors=True
                    )
                
                page = context.new_page()
                
                # 先访问主页获取/更新 Cookie
                self.log("🌐 正在连接 Gallica 获取安全令牌...")
                page.goto("https://gallica.bnf.fr/", wait_until="domcontentloaded")
                time.sleep(3)

                def fetch_sru_xml(query, max_records, start_record):
                    """内部函数：使用 Playwright 页面请求抓取 SRU XML，如果遇到验证码则在浏览器中解决"""
                    import urllib.parse
                    
                    params = {
                        'operation': 'searchRetrieve',
                        'version': '1.2',
                        'query': query,
                        'maximumRecords': max_records,
                        'startRecord': start_record
                    }
                    query_string = urllib.parse.urlencode(params)
                    url = f"{SRU_URL}?{query_string}"
                    
                    for attempt in range(self.max_retries):
                        if not self.is_running: break
                        try:
                            # 优先尝试使用 context.request.get (速度快)
                            resp = context.request.get(url, timeout=30000)
                            content = resp.text()
                            
                            # 如果遇到反爬或者500，切换到可见的 page.goto 处理
                            if "Vérification de sécurité" in content or resp.status in [403, 500]:
                                self.log(f"⚠️ 触发反爬或服务器错误 (状态码 {resp.status})，尝试在浏览器中打开并验证...")
                                try:
                                    page.goto(url, timeout=45000)
                                except Exception as goto_err:
                                    self.log(f"⚠️ 浏览器导航异常: {str(goto_err)[:30]}，尝试继续...")
                                
                                # 等待用户手动解决验证码或页面加载完成
                                try:
                                    # 很多时候 XML 响应在 Firefox 中被包裹在 iframe 或者特殊的 viewer 里
                                    # 改为等待更通用的标识或网络空闲
                                    page.wait_for_load_state("networkidle", timeout=15000)
                                except PlaywrightTimeoutError:
                                    # 如果网络一直不空闲，检查一下页面是否已经包含我们想要的元素
                                    content = page.content()
                                if "srw:searchRetrieveResponse" not in content and "srw:numberOfRecords" not in content:
                                         time.sleep(3)
                                
                                # 检查是否遇到了 Gallica 的 500 内部服务器错误页面
                                content = page.content()
                                if "500" in content and "Internal Server Error" in content and "arkDispatcherServlet" in content:
                                    self.log(f"  ⚠️ Gallica 元数据服务器内部崩溃 (500 Error)，跳过当前页 ({start_record})。")
                                    return None
                                
                                # Firefox 查看 XML 会包裹在 HTML 中，使用 evaluate 提取原始文本
                                try:
                                    content = page.evaluate("document.documentElement.outerHTML")
                                except Exception:
                                    content = page.content()
                                # 尝试清理包裹的 HTML 标签，或者直接喂给 bs4，bs4 通常能容错
                                if context.storage_state:
                                    # 保存更新后的 cookie
                                    context.storage_state(path=AUTH_STATE_PATH)
                            
                            soup = BeautifulSoup(content, 'xml')
                            if soup.find('srw:searchRetrieveResponse'):
                                return soup
                            else:
                                raise Exception("XML 格式不正确或为空")
                                
                        except Exception as e:
                            wait_time = 2 ** attempt + random.uniform(0, 1)
                            self.log(f"⚠️ API 请求出错 (尝试 {attempt+1}/{self.max_retries}): {str(e)[:40]}...等待 {wait_time:.1f}s")
                            time.sleep(wait_time)
                    return None

                # 获取总数逻辑
                total_gallica_records = 0
                for year_range in YEAR_RANGES:
                    query = BASE_CQL_QUERY + year_range
                    soup = fetch_sru_xml(query, 1, 1)
                    if soup:
                        total_tag = soup.find('srw:numberOfRecords')
                        if total_tag:
                            total_gallica_records += int(total_tag.text)

                if total_gallica_records == 0:
                    self.log("❌ 无法获取任何记录数，元数据线程退出。")
                    return
                    
                actual_target = min(self.target_records, total_gallica_records)
                
                cursor.execute("SELECT COUNT(*) FROM books")
                existing_count = cursor.fetchone()[0]
                
                if existing_count >= actual_target:
                    self.log(f"🎉 数据库中已有 {existing_count} 条记录，元数据已全部拉取完毕！(目标: {actual_target})")
                    self.update_progress(1, existing_count, actual_target, "完成")
                    return
                    
                self.log(f"📚 [阶段一] 开始获取 Gallica 文献元数据 (目标: {actual_target} 本, 已有: {existing_count} 本)")
                
                meta_count = existing_count
                page_size = 50
                
                for year_range in YEAR_RANGES:
                    if not self.is_running or meta_count >= actual_target: break
                    
                    query = BASE_CQL_QUERY + year_range
                    self.log(f"🔎 正在按年份区间检索: {year_range}")
                    
                    soup = fetch_sru_xml(query, 1, 1)
                    range_total = 0
                    if soup:
                        total_tag = soup.find('srw:numberOfRecords')
                        if total_tag:
                            range_total = int(total_tag.text)
                    
                    if range_total == 0: 
                        self.log(f"⚠️ 无法获取 {year_range} 的记录数，跳过。")
                        continue
                    self.log(f"   找到 {range_total} 本")
                    
                    start_record = 1
                    while start_record <= range_total and meta_count < actual_target and self.is_running:
                        current_page_size = min(page_size, range_total - start_record + 1)
                        if current_page_size <= 0: break
                        
                        soup = fetch_sru_xml(query, current_page_size, start_record)
                        
                        if not soup:
                            self.log("❌ 连续多次请求失败，跳过此页继续。")
                            start_record += page_size
                            continue
                            
                        records = soup.find_all('srw:record')
                        if not records:
                            break
                        
                        new_inserted = 0
                        for record in records:
                            if not self.is_running: break
                            dc_data = record.find('oai_dc:dc')
                            if not dc_data: continue
                            
                            id_tag = dc_data.find('dc:identifier')
                            ark_url = id_tag.text if id_tag else ""
                            ark_id = ark_url.split('/')[-1] if ark_url else ""
                            if not ark_id: continue
                            
                            title = dc_data.find('dc:title').text if dc_data.find('dc:title') else "Unknown"
                            author = dc_data.find('dc:creator').text if dc_data.find('dc:creator') else "Unknown"
                            year = dc_data.find('dc:date').text if dc_data.find('dc:date') else "Unknown"
                            
                            try:
                                cursor.execute('''
                                    INSERT INTO books 
                                    (ark_id, title, author, publish_year, language, doc_type, gallica_url)
                                    VALUES (?, ?, ?, ?, 'fre', 'monographie', ?)
                                ''', (ark_id, title, author, year, ark_url))
                                new_inserted += 1
                                meta_count += 1
                            except sqlite3.IntegrityError:
                                pass
                            
                        conn.commit()
                        self.update_progress(1, meta_count, actual_target, "获取中...")
                        if new_inserted > 0:
                            self.log(f"  -> 已获取元数据: {meta_count} / {actual_target} 本")
                        
                        time.sleep(random.uniform(1.5, 3.0))
                        start_record += page_size

                self.log("✅ 阶段一：元数据拉取完成！\n")
            
        except Exception as e:
            self.log(f"❌ 元数据抓取发生致命错误: {str(e)}")
        finally:
            conn.close()

    def stop(self):
        self.is_running = False

# ================= 浏览器爬虫线程 =================
class PlaywrightCrawlerThread(threading.Thread):
    def __init__(self, log_queue, progress_queue, target_records, max_retries):
        super().__init__()
        self.log_queue = log_queue
        self.progress_queue = progress_queue
        self.target_records = target_records
        self.max_retries = max_retries
        self.is_running = True
        self.daemon = True

    def log(self, message):
        self.log_queue.put(message)

    def update_progress(self, phase, current, total, eta_str=""):
        self.progress_queue.put({"phase": phase, "current": current, "total": total, "eta": eta_str})

    def run(self):
        try:
            conn = init_db()
            cursor = conn.cursor()
            
            # --- 阶段二：使用 Playwright 下载全文 ---
            self.log("� [阶段二] 启动浏览器抓取全文 (动态监听数据库)...")
            self.log("🌐 正在启动 Chromium 浏览器...")

            processed_count = 0
            start_time = time.time()

            with sync_playwright() as p:
                # 终极解决方案：将引擎从 Chromium 切换为 Firefox
                # Chromium 经常因为底层的安全策略与 Clash/VPN 产生代理冲突 (ERR_CONNECTION_CLOSED)
                # Firefox 对系统代理和证书的容忍度极高，能完美解决此类网络阻断问题
                self.log("🦊 正在启动 Firefox 浏览器 (绕过代理限制)...")
                browser = p.firefox.launch(
                    headless=False
                )
                
                if os.path.exists(AUTH_STATE_PATH):
                    self.log("📂 发现历史浏览器状态，尝试加载免验证 Cookie...")
                    context = browser.new_context(
                        storage_state=AUTH_STATE_PATH,
                        user_agent=random.choice(USER_AGENTS),
                        viewport={"width": 1280, "height": 800},
                        ignore_https_errors=True
                    )
                else:
                    context = browser.new_context(
                        user_agent=random.choice(USER_AGENTS),
                        viewport={"width": 1280, "height": 800},
                        ignore_https_errors=True
                    )
                    
                page = context.new_page()

                while self.is_running:
                    # 每次循环动态查询数据库中 pending 的记录
                    # 加入 error_captcha 让它也有机会重试（可能上次验证码没点过去）
                    cursor.execute('''
                        SELECT ark_id, title, text_status 
                        FROM books 
                        WHERE text_status = 'pending' 
                           OR text_status = 'error_network'
                           OR text_status = 'error_captcha'
                        ORDER BY 
                            CASE text_status 
                                WHEN 'pending' THEN 1 
                                WHEN 'error_network' THEN 2 
                                WHEN 'error_captcha' THEN 3 
                            END
                        LIMIT 1
                    ''')
                    record = cursor.fetchone()

                    if not record:
                        # 检查数据库总记录数，看是否已经到达目标
                        cursor.execute("SELECT COUNT(*) FROM books")
                        total_books = cursor.fetchone()[0]
                        
                        cursor.execute("SELECT COUNT(*) FROM books WHERE text_status = 'downloaded'")
                        downloaded_books = cursor.fetchone()[0]
                        
                        cursor.execute("SELECT COUNT(*) FROM books WHERE text_status LIKE 'error%'")
                        error_books = cursor.fetchone()[0]
                        
                        # 把 error_captcha 排除在“已明确失败无法再试”的统计之外，因为我们希望继续重试它
                        cursor.execute("SELECT COUNT(*) FROM books WHERE text_status = 'error_captcha'")
                        captcha_books = cursor.fetchone()[0]
                        
                        hard_error_books = error_books - captcha_books
                        
                        self.update_progress(2, downloaded_books + hard_error_books, total_books, "监听中...")
                        
                        # 如果 (已下载 + 绝对失败的) >= 总数，并且没有需要验证码的，说明确实跑完了
                        if total_books > 0 and (downloaded_books + hard_error_books) >= total_books and captcha_books == 0:
                             self.log("🎉 所有文献正文处理完毕（含成功与不可恢复错误）！")
                             break
                        else:
                             # 如果还有没下载完的，或者元数据还没拉完，就等一等
                             time.sleep(5)
                             continue

                    ark_id, title, old_status = record
                    
                    # 为了计算进度，获取最新的统计
                    cursor.execute("SELECT COUNT(*) FROM books")
                    total_books = cursor.fetchone()[0]
                    cursor.execute("SELECT COUNT(*) FROM books WHERE text_status = 'downloaded' OR text_status LIKE 'error%'")
                    processed_books = cursor.fetchone()[0]

                    url = f"https://gallica.bnf.fr/ark:/12148/{ark_id}.texteBrut"
                    self.log(f"\n[{processed_books+1}/{total_books}] 正在抓取: {title[:20]}...")
                    
                    success = False
                    for attempt in range(self.max_retries):
                        if not self.is_running: break
                        
                        try:
                            if attempt > 0:
                                self.log(f"  🔄 第 {attempt+1} 次重试...")
                                
                            # 添加随机延迟防止被识别为机器人
                            time.sleep(random.uniform(2.0, 5.0))
                            
                            try:
                                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                            except Exception as goto_err:
                                err_str = str(goto_err)
                                if "NS_ERROR_NET_INTERRUPT" in err_str or "NS_BINDING_CANCELLED" in err_str:
                                    self.log("  ⚠️ Firefox 网络中断或被取消，可能是代理波动，将重试...")
                                    raise Exception("网络连接中断")
                                else:
                                    raise
                            
                            content = page.content()
                            
                            if "404" in content and "Not Found" in content:
                                self.log("  ⚠️ 该文献的纯文本版本在 Gallica 服务器上不存在 (404 Not Found)。")
                                cursor.execute("UPDATE books SET text_status = 'error_404' WHERE ark_id = ?", (ark_id,))
                                conn.commit()
                                success = True  # 明确失败，不再重试
                                break
                            
                            if "500" in content and "Internal Server Error" in content:
                                self.log("  ⚠️ Gallica 服务器内部错误 (500 Internal Server Error)，跳过此文献。")
                                cursor.execute("UPDATE books SET text_status = 'error_500' WHERE ark_id = ?", (ark_id,))
                                conn.commit()
                                success = True  # 明确失败，不再重试
                                break # 彻底跳过这本书，不重试了

                            if "400" in content and "Bad Request" in content and "malformée" in content:
                                self.log("  ⚠️ ARK ID 格式错误或不支持纯文本 (400 Bad Request)，跳过此文献。")
                                cursor.execute("UPDATE books SET text_status = 'error_400' WHERE ark_id = ?", (ark_id,))
                                conn.commit()
                                success = True  # 明确失败，不再重试
                                break

                            if "Vérification de sécurité" in content or "tarteaucitron" in content:
                                self.log("  ⚠️ 遇到安全验证！请在弹出的浏览器中手动点击...")
                                try:
                                    # 给予充足的时间让用户手动点击验证码
                                    page.wait_for_selector("pre", timeout=120000) 
                                    self.log("  ✅ 验证通过！正在保存登录状态供后续免验证使用...")
                                    context.storage_state(path=AUTH_STATE_PATH)
                                except PlaywrightTimeoutError:
                                    self.log("  ❌ 验证超时，跳过此条记录。")
                                    cursor.execute("UPDATE books SET text_status = 'error_captcha' WHERE ark_id = ?", (ark_id,))
                                    conn.commit()
                                    err_msg = "验证超时"
                                    # 验证超时时不应立刻判定全盘失败，保留环境继续下一个
                                    break
                            
                            try:
                                text_content = page.locator("pre").inner_text(timeout=5000)
                            except PlaywrightTimeoutError:
                                text_content = page.locator("body").inner_text(timeout=5000)

                            if len(text_content) > 100 and "Vérification de sécurité" not in text_content:
                                self.log(f"  ✅ 下载成功！获取文本 {len(text_content)} 字符。")
                                cursor.execute("UPDATE books SET text_content = ?, text_status = 'downloaded' WHERE ark_id = ?", 
                                             (text_content, ark_id))
                                conn.commit()
                                success = True
                                break
                            else:
                                self.log(f"  ⚠️ 获取的文本异常或过短。")
                                cursor.execute("UPDATE books SET text_status = 'error' WHERE ark_id = ?", (ark_id,))
                                conn.commit()
                                
                        except Exception as e:
                            self.log(f"  ❌ 请求失败: {str(e)[:40]}")
                            # 标记为 error_network，稍后会自动重试
                            cursor.execute("UPDATE books SET text_status = 'error_network' WHERE ark_id = ?", (ark_id,))
                            conn.commit()
                            time.sleep(3)
                    
                    if not success and self.is_running:
                        self.log(f"  ❌ {title[:20]} 抓取失败。")
                        # 如果是验证码超时，保持为 error_captcha，下次循环会重试
                        if "验证超时" in locals().get('err_msg', '') or old_status == 'error_captcha':
                            cursor.execute("UPDATE books SET text_status = 'error_captcha' WHERE ark_id = ?", (ark_id,))
                        else:
                            cursor.execute("UPDATE books SET text_status = 'error' WHERE ark_id = ? AND text_status != 'error_404'", (ark_id,))
                        conn.commit()

                    processed_count += 1
                    
                    elapsed = time.time() - start_time
                    avg_time = elapsed / processed_count if processed_count > 0 else 0
                    remaining = total_books - processed_books - 1
                    eta_sec = remaining * avg_time
                    
                    if eta_sec > 3600:
                        eta_str = f"ETA: {int(eta_sec//3600)}小时 {int((eta_sec%3600)//60)}分钟"
                    else:
                        eta_str = f"ETA: {int(eta_sec//60)}分 {int(eta_sec%60)}秒"
                    
                    self.update_progress(2, processed_books + 1, total_books, eta_str)
                    
                    time.sleep(3)

                browser.close()
                
            conn.close()
            if self.is_running:
                self.log("\n🎉 本次浏览器抓取任务全部完成！")
            
        except Exception as e:
            self.log(f"❌ 浏览器线程发生致命错误: {str(e)}")
            self.is_running = False

    def stop(self):
        self.is_running = False

# ================= GUI 界面 =================
class PlaywrightCrawlerGUI:
    def __init__(self, root):
        self.root = root
        self.root.title("Gallica 涉华语料可视化抓取台 (Playwright 防封版)")
        self.root.geometry("850x650")
        
        self.log_queue = queue.Queue()
        self.progress_queue = queue.Queue()
        self.metadata_thread = None
        self.playwright_thread = None
        
        self.setup_ui()
        self.check_queues()

    def setup_ui(self):
        # 顶部控制面板
        control_frame = ttk.LabelFrame(self.root, text="任务控制", padding=15)
        control_frame.pack(fill=X, padx=15, pady=10)
        
        # 目标数量
        ttk.Label(control_frame, text="目标抓取数量:").grid(row=0, column=0, padx=5, pady=5, sticky=W)
        self.target_var = tk.StringVar(value="all") # 因为优化了检索，总数不会离谱，可以放心用 all
        ttk.Entry(control_frame, textvariable=self.target_var, width=10).grid(row=0, column=1, padx=5, pady=5, sticky=W)
        
        # 失败重试次数
        ttk.Label(control_frame, text="失败重试次数:").grid(row=0, column=2, padx=15, pady=5, sticky=W)
        self.retry_var = tk.StringVar(value="3")
        ttk.Entry(control_frame, textvariable=self.retry_var, width=5).grid(row=0, column=3, padx=5, pady=5, sticky=W)
        
        # 按钮
        self.start_btn = ttk.Button(control_frame, text="▶ 启动真实浏览器爬取", bootstyle=SUCCESS, command=self.start_crawler)
        self.start_btn.grid(row=0, column=4, padx=20, pady=5)
        
        self.stop_btn = ttk.Button(control_frame, text="⏹ 停止", bootstyle=DANGER, command=self.stop_crawler, state=DISABLED)
        self.stop_btn.grid(row=0, column=5, padx=5, pady=5)
        
        # 提示信息
        help_text = "💡 提示: 启动后会自动打开 Chromium 浏览器。如果页面显示 'Vérification de sécurité'，请直接在浏览器中手动点击验证！验证一次后可连续抓取多本。"
        ttk.Label(control_frame, text=help_text, font=("Helvetica", 9), foreground="#17a2b8").grid(row=1, column=0, columnspan=6, pady=(10,0), sticky=W)

        # 进度条区域
        progress_frame = ttk.Frame(self.root, padding=15)
        progress_frame.pack(fill=X, padx=0, pady=0)
        
        # 阶段一进度条
        ttk.Label(progress_frame, text="元数据抓取:", font=("Helvetica", 9)).grid(row=0, column=0, sticky=W, pady=5)
        self.pbar1 = ttk.Progressbar(progress_frame, bootstyle=INFO, mode='determinate')
        self.pbar1.grid(row=0, column=1, sticky=EW, padx=10, pady=5)
        self.lbl_pbar1 = ttk.Label(progress_frame, text="0 / 0", font=("Helvetica", 9))
        self.lbl_pbar1.grid(row=0, column=2, sticky=E)

        # 阶段二进度条
        ttk.Label(progress_frame, text="正文下载:", font=("Helvetica", 9)).grid(row=1, column=0, sticky=W, pady=5)
        self.pbar2 = ttk.Progressbar(progress_frame, bootstyle=WARNING, mode='determinate')
        self.pbar2.grid(row=1, column=1, sticky=EW, padx=10, pady=5)
        self.lbl_pbar2 = ttk.Label(progress_frame, text="0 / 0 (ETA: --:--)", font=("Helvetica", 9, "bold"))
        self.lbl_pbar2.grid(row=1, column=2, sticky=E)
        
        progress_frame.columnconfigure(1, weight=1)

        # 日志区域
        log_frame = ttk.LabelFrame(self.root, text="实时运行日志", padding=10)
        log_frame.pack(fill=BOTH, expand=YES, padx=15, pady=(0, 15))
        
        self.log_text = scrolledtext.ScrolledText(log_frame, font=("Consolas", 10), bg="#1e1e1e", fg="#00ff00")
        self.log_text.pack(fill=BOTH, expand=YES)
        self.log("✅ Playwright 爬虫系统已就绪。")
        self.log("📊 当前策略: 优先抓取数据库中状态为 'pending' 或之前报错的文献记录。")

    def log(self, message):
        self.log_text.insert(tk.END, message + "\n")
        self.log_text.see(tk.END)

    def start_crawler(self):
        try:
            target_str = self.target_var.get().strip()
            if target_str.lower() == "all" or target_str == "":
                target = 9999999
            else:
                target = int(target_str)
            retries = int(self.retry_var.get())
        except ValueError:
            messagebox.showerror("错误", "目标数量必须是整数或填 'all'！")
            return
            
        self.start_btn.config(state=DISABLED)
        self.stop_btn.config(state=NORMAL)
        
        self.pbar1['value'] = 0
        self.pbar2['value'] = 0
        self.lbl_pbar1.config(text="初始化中...")
        self.lbl_pbar2.config(text="等待中...")
        
        self.metadata_thread = MetadataCrawlerThread(self.log_queue, self.progress_queue, target, retries)
        self.playwright_thread = PlaywrightCrawlerThread(self.log_queue, self.progress_queue, target, retries)
        
        # 预先查询数据库状态以更新进度条初始显示
        conn = init_db()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM books")
        existing_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM books WHERE text_status = 'downloaded'")
        downloaded_count = cursor.fetchone()[0]
        conn.close()
        
        # 如果填了all，以现有数量为基准预估
        est_target = existing_count if target == 9999999 else target
        self.pbar1['maximum'] = est_target
        self.pbar1['value'] = existing_count
        self.lbl_pbar1.config(text=f"{existing_count} / {est_target}  (准备中...)")
        
        self.pbar2['maximum'] = est_target
        self.pbar2['value'] = downloaded_count
        self.lbl_pbar2.config(text=f"{downloaded_count} / {est_target}  (准备中...)")
        
        self.metadata_thread.start()
        self.playwright_thread.start()

    def stop_crawler(self):
        self.log("🛑 正在发送停止信号，等待当前请求完成后结束...")
        if self.metadata_thread and self.metadata_thread.is_alive():
            self.metadata_thread.stop()
        if self.playwright_thread and self.playwright_thread.is_alive():
            self.playwright_thread.stop()
        self.start_btn.config(state=NORMAL)
        self.stop_btn.config(state=DISABLED)

    def check_queues(self):
        try:
            while True:
                msg = self.log_queue.get_nowait()
                self.log(msg)
                if "全部完成" in msg or "致命错误" in msg or "手动中止" in msg:
                    # 检查两个线程是否都已结束
                    if (not self.metadata_thread or not self.metadata_thread.is_alive()) and \
                       (not self.playwright_thread or not self.playwright_thread.is_alive()):
                        self.start_btn.config(state=NORMAL)
                        self.stop_btn.config(state=DISABLED)
        except queue.Empty:
            pass

        try:
            while True:
                prog = self.progress_queue.get_nowait()
                phase = prog.get('phase', 2)
                current = prog['current']
                total = prog['total']
                eta = prog['eta']
                
                if phase == 1:
                    self.pbar1['maximum'] = total
                    self.pbar1['value'] = current
                    self.lbl_pbar1.config(text=f"{current} / {total}  ({eta})")
                else:
                    self.pbar2['maximum'] = total
                    self.pbar2['value'] = current
                    self.lbl_pbar2.config(text=f"{current} / {total}  ({eta})")
        except queue.Empty:
            pass
            
        self.root.after(100, self.check_queues)

if __name__ == "__main__":
    app = tb.Window(themename="darkly")
    gui = PlaywrightCrawlerGUI(app)
    app.mainloop()