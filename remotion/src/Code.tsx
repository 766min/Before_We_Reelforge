import bash from "@shikijs/langs/bash";
import docker from "@shikijs/langs/docker";
import http from "@shikijs/langs/http";
import java from "@shikijs/langs/java";
import javascript from "@shikijs/langs/javascript";
import json from "@shikijs/langs/json";
import python from "@shikijs/langs/python";
import sql from "@shikijs/langs/sql";
import typescript from "@shikijs/langs/typescript";
import yaml from "@shikijs/langs/yaml";
import dark from "@shikijs/themes/dark-plus";
import { useCurrentFrame } from "remotion";
import { createHighlighterCoreSync } from "shiki/core";
import { createJavaScriptRegexEngine } from "shiki/engine/javascript";
import { Fit, keepOptions } from "./Fit";

// VS Code와 같은 문법과 색(Dark+)
const vscode = createHighlighterCoreSync({
  themes: [dark],
  langs: [bash, docker, http, java, javascript, json, python, sql, typescript, yaml],
  engine: createJavaScriptRegexEngine(),
});

/** 콘티의 language는 AI가 자유롭게 쓴다. 모르는 언어는 색 없이 보여 준다. */
const tokensOf = (code: string, language: string) => {
  const lang = language.trim().toLowerCase();
  return vscode.codeToTokensBase(code, { theme: "dark-plus", lang: vscode.getLoadedLanguages().includes(lang) ? lang : "text" });
};

export const Code = ({ language, code, on, from }: { language: string; code: string; on: number[]; from: number }) => {
  const lit = useCurrentFrame() >= from;
  return (
    <div
      style={{
        borderRadius: 24,
        background: "rgba(30,30,30,0.78)",
        backdropFilter: "blur(14px)",
        border: "2px solid rgba(255,255,255,0.16)",
        padding: "26px 0",
        textShadow: "none",
      }}
    >
      {/* 긴 코드는 화자를 가리더라도 다 보여 준다 */}
      <Fit width={936} height={760}>
        {tokensOf(code, language).map((line, n) => {
          const strong = lit && on.includes(n + 1);
          return (
            <div
              key={n}
              style={{
                display: "flex",
                minHeight: 66,
                padding: "7px 36px 7px 0",
                fontSize: 48,
                fontWeight: 500,
                letterSpacing: 0,
                lineHeight: 1.35,
                fontFamily: "'Noto Sans Mono CJK KR', monospace",
                background: strong ? "rgba(255,255,255,0.13)" : undefined,
                boxShadow: strong ? "inset 7px 0 #4fc1ff" : undefined,
              }}
            >
              <span style={{ width: 92, paddingRight: 30, flexShrink: 0, textAlign: "right", color: strong ? "#ffffff" : "#9a9a9a" }}>{n + 1}</span>
              <span style={{ whiteSpace: "pre-wrap", minWidth: 0 }}>
                {line.map(({ content, color }, i) => (
                  <span key={i} style={{ color }}>
                    {keepOptions(content)}
                  </span>
                ))}
              </span>
            </div>
          );
        })}
      </Fit>
    </div>
  );
};
