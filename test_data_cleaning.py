import sqlite3
import os
import re
import json
import requests

DB_PATH = os.path.join(os.path.dirname(__file__), "gallica_corpus_data.db")

# ChatECNU API 配置
API_KEY = "sk-7b859ceaaecb41909ad8cc657b755302"
API_URL = "https://api.chat.ecnu.edu.cn/v1/chat/completions"

# 模拟一段典型的涉华法语文献 OCR 文本 (用于测试)
MOCK_FRENCH_TEXT = """
CHAPITRE PREMIER.
DÉPART DE MARSEILLE. — ARRIVÉE A CHANG-HAÏ.

Le 15 avril 1898, je m'embarquais à Marseille sur le paquebot l'Océanien, des Messageries Maritimes, à destination de Chang-Haï.
Parmi les passagers se trouvait M. Paul Doumer, qui allait prendre possession de son poste de Gouverneur général de l'Indo-Chine.
Nous passâmes par Port-Saïd, Colombo, Aden, Singapour, Saïgon, Hong-Kong. 
A Hong-Kong, nous vîmes de nombreux navires anglais. La chaleur était accablante.
Enfin, le 20 mai, nous entrions dans le fleuve Bleu (Yang-Tsé-Kiang), et le lendemain nous débarquions à Chang-Haï, dans la concession française.
Là, je fus reçu par le Consul général de France, M. de Bezaure, et par le R. P. Favier, de la Mission catholique de Pékin.
Le commerce du thé et de la soie y est très florissant. La douane impériale chinoise, dirigée par sir Robert Hart, perçoit des taxes importantes.
"""

def clean_text(text):
    """基础文本清洗"""
    if not text: return ""
    text = re.sub(r'\n+', '\n', text)
    text = re.sub(r' +', ' ', text)
    # 移除 OCR 常见的乱码干扰符
    text = re.sub(r'[_@#$%^&*~+=<>]', '', text)
    return text.strip()

def extract_entities_with_ai(text):
    """调用大模型进行实体抽取"""
    print("\n🧠 正在调用 ChatECNU 大模型进行实体抽取...")
    
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }
    
    prompt = f"""
请分析以下近代法国涉华历史文献的法语片段。
请提取出文本中包含的实体，并将它们分类为以下四种：
1. 人物 (Person)
2. 地点 (Location)
3. 组织机构 (Organization)
4. 历史事件/特定名词 (Event)

要求：
1. 输出必须是合法的 JSON 格式。
2. JSON 结构必须如下：
{{
  "Person": ["人物1", "人物2"],
  "Location": ["地点1", "地点2"],
  "Organization": ["机构1", "机构2"],
  "Event": ["事件1"]
}}
3. 不要输出任何 JSON 之外的解释性文字。

法语文本片段：
\"\"\"{text}\"\"\"
"""
    
    payload = {
        "model": "ecnu-plus",
        "messages": [
            {"role": "system", "content": "你是一个精通法语和中国近代史的数字人文专家。"},
            {"role": "user", "content": prompt}
        ],
        "temperature": 0.3
    }
    
    try:
        # 强制不使用任何代理 (绕过系统的科学上网代理)
        session = requests.Session()
        session.trust_env = False
        
        response = session.post(API_URL, headers=headers, json=payload, timeout=30)
        response.raise_for_status()
        result = response.json()
        content = result['choices'][0]['message']['content']
        
        # 尝试解析 JSON
        content = content.replace('```json', '').replace('```', '').strip()
        entities = json.loads(content)
        return entities
    except Exception as e:
        print(f"❌ 大模型调用失败: {e}")
        if 'content' in locals():
            print(f"原始返回内容: {content}")
        return None

if __name__ == "__main__":
    print("="*60)
    print(" 🛠️ 真实 OCR 数据清洗与 AI 实体抽取测试")
    print("="*60)
    
    # 从数据库中读取真实抓取的长文本
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('select title, text_content from books where text_status="downloaded" limit 1')
    row = cursor.fetchone()
    conn.close()
    
    if not row:
        print("数据库中没有找到真实抓取的文本。")
    else:
        title, raw_text = row
        print(f"\n📖 书名: {title}")
        print(f"📄 原始文本总长度: {len(raw_text)} 字符")
        
        # 为了测试，我们截取正文中间的一段，跳过开头的版权声明
        test_snippet = raw_text[3000:4000] 
        
        print("\n【真实 OCR 文本片段 (未清洗)】:")
        print(test_snippet)
        print("-" * 60)
        
        cleaned = clean_text(test_snippet)
        print("【清洗后文本片段】:")
        print(cleaned)
        print("-" * 60)
        
        entities = extract_entities_with_ai(cleaned)
        
        if entities:
            print("\n✅ AI 实体抽取成功！结果如下：")
            print(json.dumps(entities, indent=2, ensure_ascii=False))