cls

cd $PSScriptRoot

#python webnovel_to_epub.py --update --title "Super Gene Ⅱ: Evolution" --author "Twelve-Winged Dark Seraphim" --output "epub\Super Gene Ⅱ.epub" --delay 0.3 --settle-timeout 2 --next-selector "a[data-chapter-nav=next]" --content-selector "#chr-content" --title-selector ".chr-text" 
#python webnovel_to_epub.py --update --title "Shadow Slave" --author "Guiltythree" --output "epub\Shadow Slave.epub" --delay 0.5 --settle-timeout 3 --chapters 1

#python webnovel_to_epub.py --start-url "https://novelping.com/book/shadow-slave/chapter-1-nightmare-begins" --title "Shadow Slave" --author "Guiltythree" --output "epub\Shadow Slave.epub" --delay 0.5 --settle-timeout 3 --next-selector "a[data-chapter-nav=next]" --content-selector "#chr-content" --title-selector ".chr-text" --chapters 10

#Shadow Slave
#python webnovel_to_epub.py --start-url "https://novelping.com/book/shadow-slave/chapter-2235-feeble-flame-of-hope" --title "Shadow Slave" --author "Guiltythree" --output "epub\Shadow Slave2.epub" --delay 0.5 --settle-timeout 3 --next-selector "a[data-chapter-nav=next]" --content-selector "#chr-content" --title-selector ".chr-text" --chapters 970

#Slime Evolution (old full command, kept for reference)
#python webnovel_to_epub.py --start-url "https://novelping.com/book/slime-evolution/chapter-367-uncommon" --title "Slime Evolution" --author "NunuXD" --output "epub\Slime Evolution.epub" --delay 0.5 --settle-timeout 3 --next-selector "a[data-chapter-nav=next]" --content-selector "#chr-content" --title-selector ".chr-text"

# ---------------------------------------------------------------------------
# Update every EPUB (except Super Gene, Super Gene II, The Legendary Mechanic
# and Shadow Slave). Each one resumes from the last chapter saved inside it,
# so no --start-url/--title/--author is needed. --save-every 10 saves after
# every 10 new chapters.
# ---------------------------------------------------------------------------

#Building a Martial Dao Celestial Family by Laying Low (novelarrow)
python webnovel_to_epub.py --update --output "epub\Building a Martial Dao Celestial Family by Laying Low.epub" --delay 0.5 --settle-timeout 3 --save-every 10



#Slime Evolution (novelping)
python webnovel_to_epub.py --update --output "epub\Slime Evolution.epub" --delay 0.5 --settle-timeout 3 --next-selector "a[data-chapter-nav=next]" --content-selector "#chr-content" --title-selector ".chr-text" --save-every 10

#Summoning Players into My Game (novelarrow)
python webnovel_to_epub.py --update --output "epub\Summoning Players into My Game.epub" --delay 0.5 --settle-timeout 3 --save-every 10

#Infinite Mana In The Apocalypse (novelarrow)
python webnovel_to_epub.py --update --output "epub\Infinite Mana In The Apocalypse.epub" --delay 0.5 --settle-timeout 3 --save-every 10