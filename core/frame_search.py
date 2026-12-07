"""Find reference images in a local video using timestamped visual samples."""
import asyncio
import re
import subprocess
from bisect import bisect_left, bisect_right
from contextlib import aclosing
from dataclasses import dataclass
from io import BytesIO

import cv2
import numpy as np
from PIL import Image, ImageOps

SIZE = (640, 384)
TEMPLATE_SIZE = (256, 154)
TIMESTAMP = re.compile(rb'\bn:\s*\d+\s+pts:\s*-?\d+\s+pts_time:([\d.eE+\-]+)')


@dataclass
class Appearance:
    time: float
    last: float
    samples: set[int]
    image: bytes
    start: float = 0
    end: float = 0


async def frames(path):
    width, height = SIZE
    filters = (
        "select=isnan(prev_selected_t)+gte(t-prev_selected_t\\,0.499),"
        f"scale=w='min({width},trunc({height}*dar/2)*2)':"
        f"h='min({height},trunc({width}/dar/2)*2)',"
        f"setsar=1,pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=rgb24,showinfo"
    )
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-nostdin', '-hide_banner', '-loglevel', 'info', '-i', str(path),
        '-map', '0:v:0', '-an', '-sn', '-dn', '-vf', filters, '-fps_mode', 'passthrough',
        '-threads', '1', '-f', 'rawvideo', 'pipe:1',
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        while line := await process.stderr.readline():
            match = TIMESTAMP.search(line)
            if match:
                pixels = await process.stdout.readexactly(width * height * 3)
                yield float(match[1]), np.frombuffer(pixels, np.uint8).reshape(height, width, 3)
        if await process.wait():
            raise ValueError('FFmpeg не смог прочитать видео.')
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


class Matcher:
    def __init__(self, images):
        self.detector = cv2.SIFT_create(nfeatures=420)
        self.matcher = cv2.BFMatcher()
        self.references = []
        self.templates = []
        for image in images:
            image = ImageOps.contain(image.convert('L'), SIZE)
            pixels = np.asarray(image)
            mask = np.full(pixels.shape, 255, np.uint8)
            if image.width / image.height > 1.45:
                mask[int(image.height*.80):] = 0
                mask[:int(image.height*.28), int(image.width*.82):] = 0
            points, descriptors = self.detector.detectAndCompute(pixels, mask)
            self.references.append((points, descriptors, pixels, mask))
            self.templates.append(self.make_templates(pixels) if image.width / image.height <= 1.45 else [])

    @staticmethod
    def make_templates(pixels):
        height, width = pixels.shape
        maximum = min(TEMPLATE_SIZE[0] / width, TEMPLATE_SIZE[1] / height)
        templates = []
        for fraction in np.geomspace(.20, .98, 15):
            size = round(width*maximum*fraction), round(height*maximum*fraction)
            if min(size) < 18:
                continue
            patch = cv2.resize(pixels, size, interpolation=cv2.INTER_AREA)
            detail = patch.astype(np.float32) - cv2.GaussianBlur(patch, (0, 0), 2)
            if detail.std() >= 3:
                templates.append((patch, detail))
        return templates

    @staticmethod
    def template_matches(frame, detail, templates):
        for patch, edges in templates:
            response = cv2.matchTemplate(detail, edges, cv2.TM_CCOEFF_NORMED)
            _, score, _, (x, y) = cv2.minMaxLoc(response)
            if score < .62:
                continue
            h, w = patch.shape
            candidate = frame[y:y+h, x:x+w]
            if cv2.matchTemplate(candidate, patch, cv2.TM_CCOEFF_NORMED)[0, 0] < .79:
                continue
            scores = []
            for a, b in zip(np.array_split(edges, 3), np.array_split(detail[y:y+h, x:x+w], 3)):
                if a.std() >= 3:
                    scores.append(cv2.matchTemplate(b, a, cv2.TM_CCOEFF_NORMED)[0, 0])
            if len(scores) >= 2 and min(scores) >= .42:
                return True
        return False

    def find(self, rgb):
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        points, descriptors = self.detector.detectAndCompute(gray, None)
        found = set()
        if descriptors is not None and len(descriptors) >= 2:
            found = self.feature_matches(gray, points, descriptors)
        pending = [(index, templates) for index, templates in enumerate(self.templates, 1)
                   if templates and index not in found]
        if pending:
            small = cv2.resize(gray, TEMPLATE_SIZE, interpolation=cv2.INTER_AREA)
            detail = small.astype(np.float32) - cv2.GaussianBlur(small, (0, 0), 2)
            for index, templates in pending:
                if self.template_matches(small, detail, templates):
                    found.add(index)
        return found

    def feature_matches(self, gray, points, descriptors):
        found = set()
        for index, (reference_points, reference, pixels, reference_mask) in enumerate(self.references, 1):
            if reference is None or len(reference) < 10:
                continue
            pairs = self.matcher.knnMatch(reference, descriptors, k=2)
            good = [a for a, b in pairs if a.distance < .78 * b.distance]
            # One destination point gets one vote.
            good = {m.trainIdx: m for m in sorted(good, key=lambda m: -m.distance)}
            if len(good) < 10:
                continue
            source = np.float32([reference_points[m.queryIdx].pt for m in good.values()])
            target = np.float32([points[m.trainIdx].pt for m in good.values()])
            transform, mask = cv2.estimateAffine2D(source, target, method=cv2.RANSAC,
                                                   ransacReprojThreshold=3)
            if mask is None or transform is None:
                continue
            inliers = source[mask.ravel().astype(bool)]
            if len(inliers) >= max(10, .45 * len(good)):
                size = pixels.shape[::-1]
                box = np.ptp(inliers, axis=0)
                spread = cv2.contourArea(cv2.convexHull(inliers)) / (size[0] * size[1])
                distributed = spread >= .025 and min(box / size) >= .16
                # A line of keypoints can locate a near full-frame match,
                # but only independently matched image regions can confirm it.
                aligned = (len(inliers) >= 16 and max(box / size) >= .35
                           and np.allclose(transform[:, :2], np.eye(2), atol=.13))
                if (distributed or aligned) and self.confirm(
                        gray, pixels, reference_mask, transform, strict=not distributed):
                    found.add(index)
        return found

    @staticmethod
    def confirm(frame, reference, mask, transform, *, strict=False):
        """Check structure beyond the feature points used to fit the image."""
        height, width = reference.shape
        warped = cv2.warpAffine(frame, transform, (width, height),
                                flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        covered = cv2.warpAffine(np.full(frame.shape, 255, np.uint8), transform, (width, height),
                                  flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP)
        scores = []
        for rows in np.array_split(np.arange(height), 4):
            for cols in np.array_split(np.arange(width), 4):
                sl = np.ix_(rows, cols)
                valid = (mask[sl] > 0) & (covered[sl] > 0)
                if valid.mean() < .6:
                    continue
                a = cv2.GaussianBlur(reference[sl], (5, 5), 0)[valid].astype(float)
                b = cv2.GaussianBlur(warped[sl], (5, 5), 0)[valid].astype(float)
                a -= a.mean()
                b -= b.mean()
                if a.std() >= 7:
                    scores.append(np.dot(a, b) / max(np.linalg.norm(a)*np.linalg.norm(b), 1))
        return len(scores) >= (6 if strict else 2) and np.median(scores) >= (.84 if strict else .64)


async def pauses(path, start, end):
    process = await asyncio.create_subprocess_exec(
        'ffmpeg', '-nostdin', '-hide_banner', '-ss', str(start), '-i', str(path),
        '-t', str(end-start), '-vn', '-af', 'silencedetect=noise=-32dB:d=0.16',
        '-f', 'null', '-', stdout=subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, log = await asyncio.wait_for(process.communicate(), 20)
        return [start + float(value) for value in re.findall(rb'silence_(?:start|end): ([0-9.]+)', log)]
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.communicate()


def preview_frame(path, time):
    result = subprocess.run(
        ['ffmpeg', '-nostdin', '-v', 'error', '-ss', str(time), '-i', str(path),
         '-map', '0:v:0', '-frames:v', '1',
         '-vf', "scale=w='trunc(min(640,iw*sar)/2)*2':h='trunc(ow/dar/2)*2',setsar=1",
         '-c:v', 'mjpeg', '-threads', '1', '-f', 'image2pipe', 'pipe:1'],
        capture_output=True, timeout=8, check=True)
    return result.stdout


async def search(path, images, duration, events):
    matcher = Matcher(images)
    hits = []
    cuts = []
    previous = None
    async with aclosing(frames(path)) as stream:
        async for time, rgb in stream:
            if time < 0 or time >= duration:
                continue
            miniature = cv2.resize(rgb, (32, 18)).astype(np.int16)
            if previous is not None and np.mean(np.abs(miniature - previous)) > 29:
                cuts.append(time)
            previous = miniature
            matches = matcher.find(rgb)
            if matches:
                if hits and time - hits[-1].last <= 2:
                    hits[-1].last = time
                    hits[-1].samples.update(matches)
                else:
                    preview = BytesIO()
                    Image.fromarray(rgb).save(preview, format='JPEG', quality=82)
                    hits.append(Appearance(time, time, matches, preview.getvalue()))
            events.put(('progress', time))
            await asyncio.sleep(0)
    for index, hit in enumerate(hits):
        lower = (hits[index-1].last + hit.time) / 2 if index else 0
        upper = (hit.last + hits[index+1].time) / 2 if index+1 < len(hits) else duration
        left, right = max(lower, hit.time-14), min(upper, hit.last+36)
        before = cuts[bisect_left(cuts, left):bisect_right(cuts, hit.time-1)]
        after = cuts[bisect_left(cuts, hit.last+12):bisect_right(cuts, right)]
        try:
            quiet = await pauses(path, left, right)
        except TimeoutError:
            quiet = []

        def boundary(candidates, expected):
            if not candidates:
                return expected
            def score(cut):
                pause_distance = min((abs(cut-p) for p in quiet), default=2)
                return abs(cut-expected) + 2 * min(pause_distance, 2)
            return min(candidates, key=score)

        hit.start = boundary(before, max(left, hit.time-5))
        hit.end = boundary(after, min(right, hit.last+23))
    return hits
