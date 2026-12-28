export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    // /api/ocr の処理
    if (url.pathname === "/api/ocr") {
      if (request.method === "OPTIONS") {
        return new Response(null, { status: 204, headers: corsHeaders() });
      }
      if (request.method !== "POST") {
        return jsonResponse({ error: "Method Not Allowed (POSTのみ対応)" }, 405);
      }
      return handleOcr(request, env);
    }

    // それ以外は ./public の静的ファイル（index.html など）を配信
    if (env.ASSETS) {
      return env.ASSETS.fetch(request);
    }

    return new Response("Not Found", { status: 404 });
  }
};

async function handleOcr(request, env) {
  const apiKey = env.GEMINI_API_KEY;
  if (!apiKey) {
    return jsonResponse(
      { error: "環境変数 GEMINI_API_KEY が設定されていません。Cloudflare Workers の設定から追加してください。" },
      500
    );
  }

  let body;
  try {
    body = await request.json();
  } catch {
    return jsonResponse({ error: "リクエストのJSON形式が不正です。" }, 400);
  }

  const images = Array.isArray(body?.images) ? body.images : [];
  if (images.length === 0) {
    return jsonResponse({ error: "画像データが含まれていません。" }, 400);
  }

  const imageParts = images
    .filter((img) => img && typeof img.data === "string" && img.data.length > 0)
    .map((img) => ({
      inlineData: {
        mimeType: img.mimeType || "image/jpeg",
        data: img.data
      }
    }));

  if (imageParts.length === 0) {
    return jsonResponse({ error: "有効な画像データがありません。" }, 400);
  }

  const model = (env.GEMINI_MODEL || "gemini-3.5-flash-lite").trim();
const prompt = [
    "添付された英単語帳のページ画像から、掲載されている単語情報を読み取ってください。",
    "【最重要ルール：単語の意味（ja）とフレーズ訳（phraseJa）を絶対に混同しないこと】",
    "- ja: 見出し語（en）『1語だけ』の一般的な辞書的意味を簡潔に入れる（例: en が achieve なら「〜を達成する」、abundant なら「豊富な」）。フレーズ全体の訳を ja に絶対に入れないこと。",
    "- phrase: 短い英語のミニフレーズ（2〜5語程度、記載があれば）。",
    "- phraseJa: phrase 全体の日本語訳（例: 「目標を達成する」「豊富な資源」）。",
    "  ※もし紙面上でミニフレーズの訳しか目立たない場合でも、phraseJa にはフレーズ訳を入れ、ja にはそのフレーズから余計な語を除いた『en 単体のコアな意味』を入れること。",
    "【その他のルール】",
    "- no: 見出しの通し番号（半角整数。読めない場合は null）。",
    "- pos: 品詞は「動詞」「名詞」「形容詞」「副詞」「その他」のいずれか1つ。",
    "- ページ番号、発音記号、チェックボックス、派生語、同意語、反意語、細かい解説文は無視すること。"
  ].join("\n");

  const responseSchema = {
    type: "ARRAY",
    items: {
      type: "OBJECT",
      properties: {
        no: {
          type: "INTEGER",
          nullable: true,
          description: "見出しの単語番号（整数）。記載がなければ null"
        },
        en: {
          type: "STRING",
          description: "見出しの英単語（1語）"
        },
        ja: {
          type: "STRING",
          description: "en 1語だけの簡潔な日本語の意味（例: 〜を達成する）。フレーズ訳をそのまま入れない"
        },
        pos: {
          type: "STRING",
          enum: ["動詞", "名詞", "形容詞", "副詞", "その他"],
          description: "見出し語の品詞"
        },
        phrase: {
          type: "STRING",
          description: "ミニフレーズの英文（2〜5語程度）。なければ空文字"
        },
        phraseJa: {
          type: "STRING",
          description: "phrase 全体の日本語訳（例: 目標を達成する）。なければ空文字"
        }
      },
      required: ["en", "ja", "pos", "phrase", "phraseJa"]
    }
  };

  const endpoint = `https://generativelanguage.googleapis.com/v1beta/models/${encodeURIComponent(model)}:generateContent?key=${encodeURIComponent(apiKey)}`;

  try {
    const geminiRes = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        contents: [{ parts: [{ text: prompt }, ...imageParts] }],
        generationConfig: {
          temperature: 0.1,
          responseMimeType: "application/json",
          responseSchema
        }
      })
    });

    if (!geminiRes.ok) {
      const errText = await geminiRes.text();
      return jsonResponse(
        { error: `Gemini APIエラー (${geminiRes.status} / model: ${model}): ${errText.slice(0, 200)}` },
        geminiRes.status
      );
    }

    const data = await geminiRes.json();
    const parts = data?.candidates?.[0]?.content?.parts || [];
    const textPart =
      parts.find((p) => !p.thought && typeof p.text === "string") ||
      parts.find((p) => typeof p.text === "string");

    const rawText = textPart?.text || "";
    const cleaned = rawText
      .replace(/^```(?:json)?\s*/i, "")
      .replace(/\s*```$/i, "")
      .trim();

    let parsed;
    try {
      parsed = JSON.parse(cleaned);
    } catch {
      return jsonResponse({ error: "AIの応答をJSONとして解析できませんでした。" }, 502);
    }

    const list = Array.isArray(parsed) ? parsed : parsed?.words;
    if (!Array.isArray(list)) {
      return jsonResponse({ error: "単語リストを取得できませんでした。" }, 502);
    }

    const words = list
      .filter((x) => x && x.en && x.ja)
      .map((x) => {
        const n = Math.floor(Number(x.no));
        return {
          no: Number.isFinite(n) && n >= 1 ? n : null,
          en: String(x.en).trim(),
          ja: String(x.ja).trim(),
          pos: String(x.pos || "その他").trim(),
          phrase: String(x.phrase || "").trim(),
          phraseJa: String(x.phraseJa || "").trim()
        };
      });

    return jsonResponse({ words }, 200);
  } catch (err) {
    return jsonResponse({ error: `通信エラー: ${err?.message || String(err)}` }, 500);
  }
}

function corsHeaders() {
  return {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type"
  };
}

function jsonResponse(payload, status = 200) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...corsHeaders()
    }
  });
}
