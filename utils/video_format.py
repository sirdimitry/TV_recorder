"""FFmpeg filter for newly encoded videos with a square-pixel 16:9 canvas."""
FIT_16_9 = (
    "scale=w='max(2,2*round(iw*if(gt(sar,0),sar,1)/2))':h='max(2,2*round(ih/2))',"
    "setsar=1,"
    "pad=w='32*ceil(max(iw,ih*16/9)/32)':h='18*ceil(max(iw*9/16,ih)/18)'"
    ":x='(ow-iw)/2':y='(oh-ih)/2'"
)
