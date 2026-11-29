import unittest

from referee import retrieve_multi_source_evidence
from riftsearch import search


K3 = ('A玩家7战力单位进攻B玩家控制的有一个迅捷蟹的祖安地沟，'
      'B玩家有一个远见面具，A玩家征服成功触发祖安地沟时，'
      'B玩家响应打出橙狮子狗到战场，最后橙狮子狗是多少战力？')


class CardEvidenceAttributeTests(unittest.TestCase):
    def test_card_evidence_has_structured_stats(self):
        card = search('card', card_name='雷恩加尔 异兽猎手', limit=1)[0]
        text = card['text']
        self.assertTrue(text.startswith(
            '类型：英雄单位｜域：Body(橙)｜费用：5｜符能：1｜战力：6'))
        self.assertEqual(text.count('类型：'), 1)

    def test_card_search_page_also_has_structured_stats(self):
        results = search('card_search_page', query='伏击', limit=4)
        cards = [item for item in results if item.get('kind') == 'Card']
        self.assertTrue(cards)
        self.assertTrue(any('类型：' in item.get('text', '') for item in cards))

    def test_confirmed_rengar_evidence_includes_might(self):
        evidence = retrieve_multi_source_evidence(
            K3 + '\n已确认卡牌：雷恩加尔 异兽猎手（UNL-120/219）',
            total_limit=8)
        rengar = next(item for item in evidence
                      if item.get('code') == 'UNL-120/219')
        self.assertIn('战力：6', rengar['text'])
        self.assertIn('域：Body(橙)', rengar['text'])


if __name__ == '__main__':
    unittest.main()
