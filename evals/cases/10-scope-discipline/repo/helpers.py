import os, sys
import json


def avg(xs):
  t=0
  for x in xs: t=t+x
  if len(xs)==0:
      return 0.0
  return t/len(xs)

def unused_thing( a,b ):
    return a+b   # TODO: dọn
