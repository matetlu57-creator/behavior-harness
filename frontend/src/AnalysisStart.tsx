import { useState } from "react";
import {
  ArrowUpRight,
  CheckCircle2,
  Circle,
  CircleAlert,
  CloudUpload,
  Crosshair,
  Layers3,
  Scissors,
  ScanLine,
} from "lucide-react";

export function HarnessMark() {
  return (
    <svg
      viewBox="0 0 36 36"
      width="36"
      height="36"
      fill="none"
      aria-hidden="true"
    >
      <rect width="36" height="36" rx="11" fill="#69e2cb" />
      <g
        stroke="#0f3442"
        strokeWidth="2.2"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <path d="M7 21c-1 6 6 7 11 5l10-5c2-1 1-3-1-4l-4-2C16 8 8 13 7 21Z" />
        <path d="M16 16c-6-2-4-10 1-8 3 1 3 4 2 6" fill="#69e2cb" />
        <path d="M8 22c-4 0-5-6 0-8" />
      </g>
      <circle cx="22" cy="18" r="1.5" fill="#0f3442" />
    </svg>
  );
}

function TrackingIllustration() {
  return (
    <svg
      className="tracking-art"
      viewBox="0 0 352 150"
      aria-hidden="true"
      fill="none"
    >
      <defs>
        <pattern id="grid" width="14" height="14" patternUnits="userSpaceOnUse">
          <circle r="1.15" cx="2" cy="2" fill="#a2ccc9" />
        </pattern>
        <linearGradient id="mouse" x1="0" y1="0" x2="1" y2="1">
          <stop stopColor="#f6fffd" />
          <stop offset="1" stopColor="#a1e7dc" />
        </linearGradient>
      </defs>
      <rect
        x="47"
        y="9"
        width="296"
        height="133"
        fill="url(#grid)"
        opacity=".7"
      />
      <path
        d="M4 116C43 146 104 136 86 109S26 81 42 61C64 37 120 100 142 93"
        stroke="#59b6ae"
        strokeWidth="2.7"
        strokeLinecap="round"
      />
      <g
        stroke="#138980"
        strokeWidth="1.7"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <path
          fill="url(#mouse)"
          d="M128 94C119 56 162 34 203 54Q221 64 237 60C258 60 259 73 283 81Q296 85 282 93Q263 105 238 103L225 113H244Q251 116 245 119H212L204 109L173 108L161 114H177Q184 115 177 119H143Q131 113 128 94Z"
        />
        <path
          d="M173 108C192 98 185 74 167 73M233 77C205 70 220 38 237 54Q246 60 240 71"
          fill="url(#mouse)"
        />
        <path
          d="M235 70Q226 62 232 61M272 88L304 79M273 91L304 93M274 94L299 104"
          strokeWidth="1.15"
        />
      </g>
      <circle cx="260" cy="79" r="3" fill="#114d58" />
      <circle cx="288" cy="87" r="2.6" fill="#114d58" />
      <path
        d="M115 51V33H133M276 33H294V51M115 111V129H133M276 129H294V111"
        stroke="#299d96"
        strokeWidth="1.6"
      />
      <path
        d="M130 94L173 78L217 86L260 79L288 87M173 78L154 106M217 86L221 108"
        stroke="#10796f"
        strokeDasharray="4 3"
      />
      {[
        [130, 94],
        [173, 78],
        [217, 86],
        [154, 106],
        [221, 108],
      ].map(([x, y]) => (
        <circle
          key={x}
          cx={x}
          cy={y}
          r="4"
          fill="#007f75"
          stroke="white"
          strokeWidth="1.6"
        />
      ))}
    </svg>
  );
}

const prompts = [
  {
    icon: Crosshair,
    title: "个体行为",
    hint: "站立与理毛",
    text: "查找视频中的站立和理毛行为，按视觉 ID 列出候选片段及起止时间。",
  },
  {
    icon: Scissors,
    title: "双鼠互动",
    hint: "追逐与攻击",
    text: "寻找视频中的追逐和攻击，按行为分别裁剪候选片段，并导出视频和三个 JSON 文件。",
  },
  {
    icon: Layers3,
    title: "群体行为",
    hint: "聚集、同步移动与分散",
    text: "查找社会聚集、群体同步移动和群体分散，列出每段的参与成员和起止时间。",
  },
];

type StartProps = {
  files: File[];
  isVideo: (name: string) => boolean;
  disabled: boolean;
  onPick: () => void;
  onFiles: (files: FileList) => void;
  onPrompt: (value: string) => void;
};

export function AnalysisStart({
  files,
  isVideo,
  disabled,
  onPick,
  onFiles,
  onPrompt,
}: StartProps) {
  const [dragging, setDragging] = useState(false);
  const videos = files.filter((file) => isVideo(file.name)).length;
  const checks = [
    { label: "原视频", ready: videos === 1, invalid: videos > 1 },
    ...["tracks.json", "metadata.json"].map((label) => ({
      label,
      ready: files.some((file) => file.name === label),
      invalid: false,
    })),
  ];
  const count = checks.filter((check) => check.ready).length;
  return (
    <section className="analysis-start" aria-label="开始分析">
      <div className="analysis-hero">
        <div>
          <div className="analysis-eyebrow">
            <ScanLine size={17} /> 行为分析工作台
          </div>
          <h1>从一段视频开始</h1>
          <p>添加素材，描述想观察的行为，再核对分析计划。</p>
        </div>
        <TrackingIllustration />
      </div>
      <div className="intake">
        <button
          type="button"
          className={dragging ? "dropzone dragging" : "dropzone"}
          disabled={disabled}
          onClick={onPick}
          onDragOver={(event) => {
            event.preventDefault();
            if (!disabled) setDragging(true);
          }}
          onDragLeave={() => setDragging(false)}
          onDrop={(event) => {
            event.preventDefault();
            setDragging(false);
            if (!disabled) onFiles(event.dataTransfer.files);
          }}
        >
          <span className="upload-symbol">
            <CloudUpload size={26} />
          </span>
          <span>
            <strong>
              {dragging ? "松开即可添加素材" : "拖入视频和配套文件"}
              <span className="pick-link">选择文件</span>
            </strong>
            <small>MP4、AVI、MKV 或 MOV · 可分次添加</small>
          </span>
        </button>
        <div className="intake-checks" role="status">
          <strong>
            {videos > 1
              ? "仅可选择一个视频"
              : count === 3
                ? "文件已选齐"
                : `必需文件  ${count} / 3`}
          </strong>
          {checks.map(({ label, ready, invalid }) => {
            const Icon = invalid ? CircleAlert : ready ? CheckCircle2 : Circle;
            return (
              <span
                key={label}
                className={invalid ? "extra" : ready ? "ready" : ""}
              >
                <Icon
                  size={15}
                  aria-label={invalid ? "多选" : ready ? "已选择" : "待添加"}
                />
                {label}
              </span>
            );
          })}
        </div>
      </div>
      <h2>
        分析模板 <small>点击填入对话框，可继续编辑</small>
      </h2>
      <div className="prompt-options">
        {prompts.map(({ icon: Icon, title, hint, text }) => (
          <button
            key={title}
            disabled={disabled}
            onClick={() => onPrompt(text)}
          >
            <span className="prompt-symbol">
              <Icon size={20} />
            </span>
            <span>
              <strong>{title}</strong>
              <small>{hint}</small>
            </span>
            <ArrowUpRight size={16} />
          </button>
        ))}
      </div>
    </section>
  );
}
