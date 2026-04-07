import sqlite3
import os
import time
import random
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

# ================= 配置区域 =================
DB_PATH = os.path.join(os.path.dirname(__file__), "gallica_corpus_data.db")
AUTH_STATE_PATH = os.path.join(os.path.dirname(__file__), "playwright_state_meta.json")

# 高质量检索策略:
BASE_CQL_QUERY = '(dc.title any "Chine Chinois Pékin Canton" or dc.subject any "Chine") and dc.language all "fre" and dc.type all "monographie"'

# 将年份切得非常细，防止触发 Gallica 后端的 500 错误 (每次返回的记录数越少越安全)
YEAR_RANGES = [
    " and dc.date <= 1800",
    " and dc.date > 1800 and dc.date <= 1830",
    " and dc.date > 1830 and dc.date <= 1850",
    " and dc.date > 1850 and dc.date <= 1860",
    " and dc.date > 1860 and dc.date <= 1870",
    " and dc.date > 1870 and dc.date <= 1880",
    " and dc.date > 1880 and dc.date <= 1890",
    " and dc.date > 1890 and dc.date <= 1895",
    " and dc.date > 1895 and dc.date <= 1900",
    " and dc.date > 1900 and dc.date <= 1905",
    " and dc.date > 1905 and dc.date <= 1910",
    " and dc.date > 1910 and dc.date <= 1915",
    " and dc.date > 1915 and dc.date <= 1920",
    " and dc.date > 1920 and dc.date <= 1925",
    " and dc.date > 1925 and dc.date <= 1930",
    " and dc.date > 1930 and dc.date <= 1935",
    " and dc.date > 1935 and dc.date <= 1940",
    " and dc.date > 1940 and dc.date <= 1950",
    " and dc.date > 1950"
]

def get_existing_arks(cursor):
    cursor.execute("SELECT ark_id FROM books")
    return set(row[0] for row in cursor.fetchall())

def main():
    print("🚀 启动独立元数据抓取脚本 (不干扰主程序)...")
    
    # 增加数据库超时时间，避免和主程序同时写入时发生 locked 错误
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    cursor = conn.cursor()
    
    existing_arks = get_existing_arks(cursor)
    print(f"📊 当前数据库中已有记录数: {len(existing_arks)}")
    
    with sync_playwright() as p:
        print("🦊 启动 Firefox 浏览器 (绕过代理限制)...")
        browser = p.firefox.launch(headless=False)
        
        if os.path.exists(AUTH_STATE_PATH):
            context = browser.new_context(storage_state=AUTH_STATE_PATH, ignore_https_errors=True)
        else:
            context = browser.new_context(ignore_https_errors=True)
            
        page = context.new_page()
        
        # 预热并处理验证码
        print("🌐 访问 Gallica 主页检查安全验证...")
        try:
            page.goto("https://gallica.bnf.fr/", wait_until="domcontentloaded", timeout=60000)
            time.sleep(3)
            # 等待网络闲置，确保页面安全盾加载完毕
            page.wait_for_load_state("networkidle", timeout=10000)
        except Exception as e:
            print(f"⚠️ 预热主页失败，继续执行: {e}")
        
        # 强制保存一下 cookie
        context.storage_state(path=AUTH_STATE_PATH)
        
        new_books_count = 0
        
        for year_range in YEAR_RANGES:
            query = BASE_CQL_QUERY + year_range
            print(f"\n🔎 正在检索年份区间: {year_range}")
            
            # 使用 Gallica 正常的网页搜索 URL (直接查网页，而不是请求 API)
            # URL 示例: https://gallica.bnf.fr/services/engine/search/sru?operation=searchRetrieve&version=1.2&query=... (但如果直接在浏览器中打开，Gallica有可能会重定向到前端页面或者我们直接去解析它渲染的 HTML)
            # 为了最安全的拟人化，我们直接在前端页面抓取
            import urllib.parse
            params = {
                'operation': 'searchRetrieve',
                'version': '1.2',
                'query': query,
                'collapsing': 'true',
                'exactSearch': 'false',
                'maximumRecords': 50,
                'startRecord': 0
            }
            query_string = urllib.parse.urlencode(params)
            base_url = f"https://gallica.bnf.fr/services/engine/search/sru?{query_string}"
            
            try:
                print(f"  -> 请求 URL: {base_url}")
                # 增加重试机制，防止代理偶尔的 NS_ERROR_NET_INTERRUPT 导致直接跳过该年份
                for attempt in range(3):
                    try:
                        page.goto(base_url, wait_until="domcontentloaded", timeout=60000)
                        break
                    except Exception as goto_err:
                        print(f"     网络波动重试 ({attempt+1}/3)...")
                        time.sleep(3)
                        
                time.sleep(3)
                
                content = page.content()
                if "Vérification" in content or "429 Too Many" in content or "Incapsula" in content:
                    print("⚠️ 遇到验证码或被限流，请手动处理并等待页面加载完成...")
                    try:
                        page.wait_for_selector("pre", timeout=120000)
                    except:
                        pass
                    context.storage_state(path=AUTH_STATE_PATH)
                    content = page.content()
                
                # 直接使用 BeautifulSoup 解析网页内容，寻找所有的 record 节点
                soup = BeautifulSoup(content, 'html.parser')
                
                # 获取总数
                total_records = 0
                records_tag = soup.find(string=re.compile(r'"records":\s*(\d+)'))
                if records_tag:
                    match = re.search(r'"records":\s*(\d+)', records_tag)
                    if match:
                        total_records = int(match.group(1))
                
                # 尝试第二种方式获取总数 (如果是 XML 页面)
                if total_records == 0:
                    num_tag = soup.find('srw:numberofrecords')
                    if num_tag:
                        total_records = int(num_tag.text)
                        
                # 尝试第三种方式，如果在 pre 里
                if total_records == 0:
                    try:
                        json_text = page.locator("pre").inner_text(timeout=2000)
                        import json
                        data = json.loads(json_text)
                        total_records = data.get('records', 0)
                    except:
                        pass

                print(f"📚 该区间共有 {total_records} 本书")
                
                if total_records == 0:
                    continue
                    
                pages = (total_records // 50) + (1 if total_records % 50 > 0 else 0)
                
                for page_num in range(pages):
                    start_record = page_num * 50
                    if page_num > 0:
                        params['startRecord'] = start_record
                        page_url = f"https://gallica.bnf.fr/services/engine/search/sru?{urllib.parse.urlencode(params)}"
                        print(f"  -> 获取第 {page_num+1}/{pages} 页 (start: {start_record})...")
                        
                        for attempt in range(3):
                            try:
                                page.goto(page_url, wait_until="domcontentloaded", timeout=60000)
                                break
                            except Exception as e:
                                print(f"     翻页网络波动重试 ({attempt+1}/3)...")
                                time.sleep(3)
                                
                        time.sleep(random.uniform(2.0, 4.0))
                        content = page.content()
                        
                        if "Vérification" in content or "429 Too Many" in content:
                            print("⚠️ 遇到验证码或限流，等待手动处理...")
                            try:
                                page.wait_for_selector("pre", timeout=120000)
                            except:
                                pass
                            content = page.content()
                    
                    # 使用正则直接从整个页面源码中暴力提取所有的 ARK ID, Title, Author 和 Date
                    import re
                    
                    # 如果页面是 JSON 格式包裹在 HTML 中，尝试提取 JSON
                    results_data = []
                    json_match = re.search(r'(\{.*"results":.*\})', content, re.DOTALL)
                    if json_match:
                        try:
                            import json
                            parsed = json.loads(json_match.group(1))
                            results_data = parsed.get('results', {}).get('results', [])
                        except:
                            pass
                    
                    batch_inserted = 0
                    
                    if results_data:
                        # 从 JSON 数据中提取
                        for item in results_data:
                            ark_url = item.get('ark', '')
                            ark_id = ark_url.split('/')[-1] if ark_url else ""
                            if not ark_id or ark_id in existing_arks:
                                continue
                                
                            title = item.get('title', 'Unknown')
                            author = item.get('author', 'Unknown')
                            year = item.get('date', 'Unknown')
                            
                            try:
                                cursor.execute('''
                                    INSERT INTO books 
                                    (ark_id, title, author, publish_year, language, doc_type, gallica_url)
                                    VALUES (?, ?, ?, ?, 'fre', 'monographie', ?)
                                ''', (ark_id, title, author, year, ark_url))
                                existing_arks.add(ark_id)
                                batch_inserted += 1
                                new_books_count += 1
                            except sqlite3.IntegrityError:
                                pass
                    else:
                        # 如果是 XML 页面，用 bs4 提取
                        soup = BeautifulSoup(content, 'xml')
                        records = soup.find_all('srw:record')
                        if not records:
                            # 降级尝试 html 解析
                            soup = BeautifulSoup(content, 'html.parser')
                            records = soup.find_all('srw:record')
                            
                        for record in records:
                            dc_data = record.find('oai_dc:dc')
                            if not dc_data: continue
                            
                            id_tag = dc_data.find('dc:identifier')
                            ark_url = id_tag.text if id_tag else ""
                            ark_id = ark_url.split('/')[-1] if ark_url else ""
                            if not ark_id or ark_id in existing_arks: continue
                            
                            title = dc_data.find('dc:title').text if dc_data.find('dc:title') else "Unknown"
                            author = dc_data.find('dc:creator').text if dc_data.find('dc:creator') else "Unknown"
                            year = dc_data.find('dc:date').text if dc_data.find('dc:date') else "Unknown"
                            
                            try:
                                cursor.execute('''
                                    INSERT INTO books 
                                    (ark_id, title, author, publish_year, language, doc_type, gallica_url)
                                    VALUES (?, ?, ?, ?, 'fre', 'monographie', ?)
                                ''', (ark_id, title, author, year, ark_url))
                                existing_arks.add(ark_id)
                                batch_inserted += 1
                                new_books_count += 1
                            except sqlite3.IntegrityError:
                                pass
                                
                    if batch_inserted > 0:
                        conn.commit()
                        print(f"  ✅ 成功插入 {batch_inserted} 条新元数据 (累计新增: {new_books_count})")
                        
            except Exception as e:
                print(f"❌ 获取该区间时发生错误: {str(e)[:100]}")
                continue
                
        browser.close()
    
    conn.close()
    print(f"\n🎉 独立元数据抓取完成！共新增 {new_books_count} 条记录。")

if __name__ == "__main__":
    main()
