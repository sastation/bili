#!/bin/bash
# 用于下载合集中所有的视频或音频

ftype=$1
bvid=$2

usage="$0 {video|audio} {BVID} "

if [ "x"$bvid == "x" ]; then
    echo "No BVID", $usage
    exit -1
fi

url="https://www.bilibili.com/video/${bvid}" 

if [ "x"$ftype == "xaudio" ]; then
    folder="./audio"
    yt-dlp -x -o "./${folder}/%(title)s.%(ext)s" --cookies ./cookie.txt $url

else
    folder="./video"
    yt-dlp --write-subs -f "bv*[height<=720]+ba" -o "./${folder}/%(title)s.%(ext)s" \
	  --cookies ./cookie.txt $url
fi


exit 0

## yt-dlp下载B站视频、音频
- 下载视频
    yt-dlp --write-subs -f "bv*[height<=720]+ba" \
      --cookies cookie.txt "https://www.bilibili.com/video/BV1uWxxeCEyJ"
- 只下载音频
    yt-dlp -x -f "ba" -o "./audio/%(title)s.%(ext)s"  \
      --cookies cookie.txt "https://www.bilibili.com/video/BV1uWxxeCEyJ"
- 下载多P视频中的某一个
    yt-dlp "https://www.bilibili.com/video/BV1Uc411J7Gn/?p=15" --cookies cookie.txt
- 说明
  -o "./autdio/%(title)s.%(ext)s": 指定下载后的保存文件名, "./<folder/(文件名).(后缀)"
  -write-subs: 下载默认弹幕
  -f "bv*[height<=720]+ba": 指定下载格式, bv*[heigh<=720]: 最佳视频格式[最高分辨率<=720p], ba:最佳音频格式
  --cookies: 使用cookie文件进行登录访问
  -x: 只下载音频

## 用法示例，url is youtube video
- 列出所有单视频信息:   yt-dlp -F <url>
- 列出所有字幕信息:     yt-dlp --list-subs <url>
- 列出所有缩略图信息:   yt-dlp --list-thumbnails <url>
- 多线程下载选择格式：  yt-dlp -N 10 -f 140+616 --write-all-thumbnails <url>
- 选择字幕语言：        yt-dlp --write-subs --sub-langs "en" --convert-subs srt <url>
- 只下载字幕:           yt-dlp --skip-download --write-auto-subs --sub-langs "zh-Hans-en" --convert-sub srt <url>
- 下载视频描述信息：    yt-dlp --wirte-description --write-info-json <url>
- 更新 yt-dlp:          yt-dlp -U


yt-dlp 插件下载 ASS 格式 Bilibili 弹幕, 及 mpv 带弹幕观看 Bilibili 视频, yt-dlp-danmaku.
