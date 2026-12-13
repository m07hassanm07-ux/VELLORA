"""Engineering measurements in PDF points after scale calibration."""
from math import hypot


def calibrated_scale(paper_points, known_length):
    """Return real-world units per PDF point from a measured reference."""
    if paper_points <= 0 or known_length <= 0:
        raise ValueError('اختر مسافة مرجعية وطولًا فعليًا أكبر من الصفر.')
    return known_length / paper_points


def distance(start, end, units_per_point):
    if units_per_point <= 0:raise ValueError('اضبط مقياس الرسم أولًا.')
    return hypot(end[0]-start[0], end[1]-start[1]) * units_per_point


def area(points, units_per_point):
    if units_per_point <= 0:raise ValueError('اضبط مقياس الرسم أولًا.')
    if len(points)<3:raise ValueError('تحتاج المساحة إلى ثلاث نقاط على الأقل.')
    total=sum(x1*y2-x2*y1 for (x1,y1),(x2,y2) in
              zip(points,points[1:]+points[:1]))
    return abs(total)*units_per_point**2/2
