// Qwen 3 与 Audio 3.1 的系统音色不能混用。模型跟随音色，不根据描述是否为空切换。
export const qwenVoiceGroups = [
  {
    label: 'Qwen Audio 3.1 Flash · 支持配音描述',
    voices: [
      { value: 'longanhuan_v3.1', label: '龙安欢 · 女声', supportsInstructions: true },
      { value: 'xunanchuan_v3.1', label: '许南川 · 男声', supportsInstructions: true },
      { value: 'anmingyuan_v3.1', label: '安明远 · 清亮自然男声', supportsInstructions: true },
      { value: 'xieshurou_v3.1', label: '谢舒柔 · 柔和知性女声', supportsInstructions: true },
      { value: 'baianran_v3.1', label: '白安然 · 低沉气声女声', supportsInstructions: true },
      { value: 'longshu_v3.1', label: '龙书 · 沉稳磁性男声', supportsInstructions: true },
      { value: 'longze_v3.1', label: '龙泽 · 温暖男声', supportsInstructions: true },
      { value: 'longhao_v3.1', label: '龙浩 · 忧郁男声', supportsInstructions: true },
    ],
  },
  {
    label: '经典叙述 · 仅基础合成',
    voices: [
      { value: 'Elias', label: '墨讲师 · 女性讲述感（默认）', supportsInstructions: false },
      { value: 'Eldric Sage', label: '沧明子 · 沉稳睿智老者', supportsInstructions: false },
      { value: 'Vincent', label: '田叔 · 沙哑烟嗓男声', supportsInstructions: false },
      { value: 'Neil', label: '阿闻 · 新闻主持男声', supportsInstructions: false },
      { value: 'Arthur', label: '徐大爷 · 沧桑老者', supportsInstructions: false },
      { value: 'Seren', label: '小婉 · 舒缓女声', supportsInstructions: false },
      { value: 'Maia', label: '四月 · 知性温柔女声', supportsInstructions: false },
      { value: 'Serena', label: '苏瑶 · 温柔自然女声', supportsInstructions: false },
    ],
  },
  {
    label: '其他普通话 · 仅基础合成',
    voices: [
      { value: 'Cherry', label: '芊悦 · 阳光亲切女声', supportsInstructions: false },
      { value: 'Ethan', label: '晨煦 · 温暖活力男声', supportsInstructions: false },
      { value: 'Chelsie', label: '千雪 · 二次元女友', supportsInstructions: false },
      { value: 'Momo', label: '茉兔 · 撒娇搞怪女声', supportsInstructions: false },
      { value: 'Vivian', label: '十三 · 可爱小暴躁女声', supportsInstructions: false },
      { value: 'Moon', label: '月白 · 率性帅气男声', supportsInstructions: false },
      { value: 'Kai', label: '凯 · 温柔耳语男声', supportsInstructions: false },
      { value: 'Nofish', label: '不吃鱼 · 设计师男声', supportsInstructions: false },
      { value: 'Bella', label: '萌宝 · 萝莉女声', supportsInstructions: false },
      { value: 'Mia', label: '乖小妹 · 温顺女声', supportsInstructions: false },
      { value: 'Mochi', label: '沙小弥 · 小大人男声', supportsInstructions: false },
      { value: 'Bellona', label: '燕铮莺 · 洪亮鲜活女声', supportsInstructions: false },
      { value: 'Bunny', label: '萌小姬 · 小萝莉女声', supportsInstructions: false },
      { value: 'Nini', label: '邻家妹妹 · 亲切女声', supportsInstructions: false },
      { value: 'Pip', label: '顽屁小孩 · 男童声', supportsInstructions: false },
      { value: 'Stella', label: '少女阿月 · 少女声', supportsInstructions: false },
    ],
  },
  {
    label: '国际音色 · 仅基础合成（不填配音描述）',
    voices: [
      { value: 'Jennifer', label: '詹妮弗 · 电影感美语女声', supportsInstructions: false },
      { value: 'Ryan', label: '甜茶 · 戏感美语男声', supportsInstructions: false },
      { value: 'Katerina', label: '卡捷琳娜 · 成熟御姐', supportsInstructions: false },
      { value: 'Aiden', label: '艾登 · 美语大男孩', supportsInstructions: false },
      { value: 'Bodega', label: '博德加 · 西班牙语男声', supportsInstructions: false },
      { value: 'Sonrisa', label: '索尼莎 · 拉美女声', supportsInstructions: false },
      { value: 'Alek', label: '阿列克 · 俄语男声', supportsInstructions: false },
      { value: 'Dolce', label: '多尔切 · 意大利语男声', supportsInstructions: false },
      { value: 'Sohee', label: '素熙 · 韩语女声', supportsInstructions: false },
      { value: 'Ono Anna', label: '小野杏 · 日语女声', supportsInstructions: false },
      { value: 'Lenn', label: '莱恩 · 德语男声', supportsInstructions: false },
      { value: 'Emilien', label: '埃米尔安 · 法语男声', supportsInstructions: false },
      { value: 'Andre', label: '安德雷 · 磁性沉稳男声', supportsInstructions: false },
      { value: 'Radio Gol', label: '拉迪奥·戈尔 · 男声', supportsInstructions: false },
    ],
  },
  {
    label: '方言音色 · 仅基础合成（不填配音描述）',
    voices: [
      { value: 'Jada', label: '上海-阿珍 · 上海女声', supportsInstructions: false },
      { value: 'Dylan', label: '北京-晓东 · 北京男声', supportsInstructions: false },
      { value: 'Li', label: '南京-老李 · 南京男声', supportsInstructions: false },
      { value: 'Marcus', label: '陕西-秦川 · 陕西男声', supportsInstructions: false },
      { value: 'Roy', label: '闽南-阿杰 · 闽南男声', supportsInstructions: false },
      { value: 'Peter', label: '天津-李彼得 · 天津男声', supportsInstructions: false },
      { value: 'Sunny', label: '四川-晴儿 · 四川女声', supportsInstructions: false },
      { value: 'Eric', label: '四川-程川 · 四川男声', supportsInstructions: false },
      { value: 'Rocky', label: '粤语-阿强 · 粤语男声', supportsInstructions: false },
      { value: 'Kiki', label: '粤语-阿清 · 粤语女声', supportsInstructions: false },
    ],
  },
]

const voices = new Map(qwenVoiceGroups.flatMap(group => group.voices).map(voice => [voice.value, voice]))
export const qwenVoice = id => voices.get(id || 'Elias')

export function qwenVoiceWarning(id, instructions) {
  if (!qwenVoice(id)) return '未识别这个 Qwen 音色，请重新选择系统音色。'
  if (!qwenVoice(id).supportsInstructions && String(instructions || '').trim()) {
    return '旧版语气模型已下线。保留原音色请清空配音描述；保留描述请改选 Qwen Audio 3.1 Flash 音色。'
  }
  return ''
}

export function qwenCostNote(id) {
  if (!qwenVoice(id)) return ''
  return qwenVoice(id).supportsInstructions
    ? 'Qwen Audio 3.1 Flash · 按输入和输出 Token 计费，配音描述可选。'
    : 'Qwen3 Flash · 按字符计费，仅基础合成。'
}
